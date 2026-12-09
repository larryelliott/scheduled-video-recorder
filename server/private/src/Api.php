<?php
/** Machine-to-machine endpoints (ESP8266 light sensor and the Windows agent). */
final class Api
{
    public const UPLOAD_CHUNK_BYTES = 1024 * 1024;
    public const JSON_UPLOAD_CHUNK_BYTES = 256 * 1024;

    private static function sftpUploadMetadata(array $b): ?array
    {
        $serviceId = $b['service_id'] ?? null;
        $name = $b['name'] ?? null;
        $expectedLength = $b['expected_bytes'] ?? null;
        $uploadId = $b['upload_id'] ?? null;
        if (!is_int($serviceId) || $serviceId <= 0 || !is_string($name)
            || !is_int($expectedLength) || $expectedLength <= 0 || !is_string($uploadId)
            || !preg_match('/^[a-f0-9]{32}$/', $uploadId)) {
            return null;
        }
        $safeName = safe_filename($name);
        if ($safeName === '' || !preg_match('/\.(mp4|mkv|mov)$/i', $safeName)
            || Services::get($serviceId) === null) {
            return null;
        }
        $directory = trim((string)Env::get('AGENT_UPLOAD_DIR', ''));
        $realDirectory = $directory !== '' ? realpath($directory) : false;
        if ($realDirectory === false || !is_dir($realDirectory)
            || !is_readable($realDirectory) || !is_writable($realDirectory)) {
            return null;
        }
        $publicDirectory = realpath(dirname(APP_DIR) . '/public');
        if ($publicDirectory !== false) {
            $publicPrefix = rtrim(str_replace(['/', '\\'], DIRECTORY_SEPARATOR, $publicDirectory), DIRECTORY_SEPARATOR)
                . DIRECTORY_SEPARATOR;
            $uploadPrefix = rtrim(str_replace(['/', '\\'], DIRECTORY_SEPARATOR, $realDirectory), DIRECTORY_SEPARATOR)
                . DIRECTORY_SEPARATOR;
            if (str_starts_with(strtolower($uploadPrefix), strtolower($publicPrefix))) {
                return null;
            }
        }
        $remoteName = 'incoming-' . hash('sha256', $serviceId . "\0" . $safeName . "\0" . $uploadId) . '.part';
        return [
            'service_id' => $serviceId,
            'name' => $safeName,
            'expected_bytes' => $expectedLength,
            'path' => $realDirectory . DIRECTORY_SEPARATOR . $remoteName,
            'remote_name' => $remoteName,
        ];
    }

    /** Prepares metadata only; video bytes arrive through the restricted SFTP account. */
    public static function prepareSftpUpload(array $b): array
    {
        $upload = self::sftpUploadMetadata($b);
        if ($upload === null) {
            return ['ok' => false, 'error' => 'Invalid upload metadata or AGENT_UPLOAD_DIR is not accessible.'];
        }
        return ['ok' => true, 'remote_name' => $upload['remote_name']];
    }

    /** Verifies and registers a completed SFTP upload without accepting a client-supplied path. */
    public static function completeSftpUpload(array $b): array
    {
        $upload = self::sftpUploadMetadata($b);
        if ($upload === null) {
            return ['ok' => false, 'error' => 'Invalid upload metadata or AGENT_UPLOAD_DIR is not accessible.'];
        }
        $path = $upload['path'];
        if (is_link($path) || !is_file($path) || !is_readable($path)) {
            return ['ok' => false, 'error' => 'The SFTP staging file is missing, unreadable, or not a regular file.'];
        }
        $received = (int)filesize($path);
        if ($received !== $upload['expected_bytes']) {
            return ['ok' => false, 'error' => "Upload incomplete: got $received of {$upload['expected_bytes']} bytes."];
        }
        $result = self::finishUpload($upload['service_id'], $upload['name'], $path, -1, $upload['expected_bytes']);
        return !empty($result['ok']) ? $result + ['complete' => true, 'received' => $received] : $result;
    }

    /** Token comes in the X-Api-Token header (Authorization: Bearer also accepted). */
    public static function tokenOk(string $envKey): bool
    {
        $want = (string)Env::get($envKey, '');
        $got = (string)($_SERVER['HTTP_X_API_TOKEN'] ?? '');
        $auth = (string)($_SERVER['HTTP_AUTHORIZATION'] ?? '');
        if ($got === '' && stripos($auth, 'Bearer ') === 0) {
            $got = trim(substr($auth, 7));
        }
        return $want !== '' && strlen($want) >= 16 && hash_equals($want, $got);
    }

    /** ESP8266 reading: {lux, duration, timestamp, rssi, fw} */
    public static function esp(array $b): array
    {
        $now = Clock::now();
        $dev = (int)($b['timestamp'] ?? 0);
        // Trust the sensor's NTP clock only when it agrees with ours within 10 minutes.
        $ts = ($dev > 1600000000 && abs($dev - $now) <= 600) ? $dev : $now;
        $lux = (float)($b['lux'] ?? 0);
        $prev = Db::val('SELECT lux FROM light_events ORDER BY ts_utc DESC, id DESC LIMIT 1');
        Db::run('INSERT INTO light_events (ts_utc, lux, duration, received_utc, rssi, fw) VALUES (?, ?, ?, ?, ?, ?)',
            [$ts, $lux, (int)($b['duration'] ?? 0), $now, isset($b['rssi']) ? (int)$b['rssi'] : null,
             substr((string)($b['fw'] ?? ''), 0, 20)]);
        Monitor::seen('esp', ['lux' => $lux, 'rssi' => $b['rssi'] ?? null, 'fw' => $b['fw'] ?? '', 'uptime' => $b['uptime'] ?? null]);
        try {
            Services::lightChanged($lux, $prev === null ? null : (float)$prev, $ts);
        } catch (Throwable $e) {
            error_log('lightChanged failed: ' . $e->getMessage()); // never let this break the sensor's reply
        }
        return ['ok' => true, 'server_time' => $now];
    }

    /**
     * Agent heartbeat, every ~20 s:
     * {version, state, recording, obs_ok, disk_free_gb, message, busy_service_id, files:[{name,kind,size,mtime_utc}]}
     */
    public static function heartbeat(array $b): array
    {
        $keys = ['version', 'state', 'recording', 'obs_ok', 'disk_free_gb', 'message', 'busy_service_id'];
        $info = [];
        foreach ($keys as $k) {
            if (array_key_exists($k, $b)) {
                $info[$k] = $b[$k];
            }
        }
        Monitor::seen('agent', $info);
        if (isset($b['files']) && is_array($b['files'])) {
            Files::replaceAgentFiles($b['files']);
        }
        try {
            Schedule::refreshIfStale(600);
        } catch (Throwable $e) {
            error_log('schedule refresh failed: ' . $e->getMessage());
        }
        Services::requeueStale(isset($b['busy_service_id']) && $b['busy_service_id'] !== null ? (int)$b['busy_service_id'] : null);
        Cuts::refreshActive();
        $next = Schedule::next();
        return [
            'ok' => true,
            'server_time' => microtime(true),
            'retention_days' => Files::retentionDays(),
            'pinned' => Files::pinnedNames(),
            'next_service' => $next !== null ? Services::publicNext($next) : null,
            'job' => Services::nextJob(),
        ];
    }

    public static function recording(array $b): array
    {
        return Services::onRecording($b);
    }

    public static function job(array $b): array
    {
        return Services::onJob($b);
    }

    /** Called after the router has copied the request body to $tmpPath. */
    public static function finishUpload(
        int $serviceId,
        string $name,
        string $tmpPath,
        int $declaredLength,
        int $expectedLength = -1
    ): array
    {
        $got = (int)@filesize($tmpPath);
        if (($declaredLength >= 0 && $got !== $declaredLength)
            || ($expectedLength >= 0 && $got !== $expectedLength)) {
            @unlink($tmpPath);
            $expected = $expectedLength >= 0 ? $expectedLength : $declaredLength;
            return ['ok' => false, 'error' => "Upload incomplete: got $got of $expected bytes"];
        }
        if (Services::get($serviceId) === null) {
            @unlink($tmpPath);
            return ['ok' => false, 'error' => 'Unknown service'];
        }
        return Files::register($serviceId, $name, $tmpPath);
    }

    /** Stores one bounded chunk and registers the video only when the full expected length arrives. */
    public static function uploadChunk(
        int $serviceId,
        string $name,
        string $uploadId,
        int $offset,
        int $expectedLength,
        string $chunk,
        int $declaredLength
    ): array {
        $chunkLength = strlen($chunk);
        $safeName = safe_filename($name);
        if (!preg_match('/^[a-f0-9]{32}$/', $uploadId) || $safeName === ''
            || !preg_match('/\.(mp4|mkv|mov)$/i', $safeName)
            || $expectedLength <= 0 || $offset < 0 || $offset > $expectedLength
            || $chunkLength <= 0 || $chunkLength > self::UPLOAD_CHUNK_BYTES
            || $chunkLength > $expectedLength - $offset) {
            return ['ok' => false, 'error' => 'Invalid upload chunk metadata.'];
        }
        if ($declaredLength >= 0 && $declaredLength !== $chunkLength) {
            return ['ok' => false, 'error' => "Chunk incomplete: received $chunkLength of $declaredLength bytes."];
        }
        if (Services::get($serviceId) === null) {
            return ['ok' => false, 'error' => 'Unknown service.'];
        }

        $dir = Files::dir();
        $key = hash('sha256', $serviceId . "\0" . $safeName . "\0" . $uploadId);
        $path = $dir . '/incoming-' . $key . '.part';
        $lock = fopen($dir . '/.agent-upload.lock', 'c');
        if ($lock === false || !flock($lock, LOCK_EX)) {
            if (is_resource($lock)) {
                fclose($lock);
            }
            return ['ok' => false, 'error' => 'Could not lock the upload staging area.'];
        }

        $file = null;
        try {
            $file = fopen($path, 'c+b');
            if ($file === false) {
                return ['ok' => false, 'error' => 'Could not open the upload staging file.'];
            }
            if ($offset === 0 && !ftruncate($file, 0)) {
                return ['ok' => false, 'error' => 'Could not restart the upload staging file.'];
            }
            $stat = fstat($file);
            $received = (int)($stat['size'] ?? 0);
            if ($received > $expectedLength || $offset > $received) {
                return ['ok' => false, 'conflict' => true, 'received' => $received,
                    'error' => 'Upload offset does not match the server staging file.'];
            }

            $overlap = min($received - $offset, $chunkLength);
            if ($overlap > 0) {
                fseek($file, $offset);
                $existing = '';
                while (strlen($existing) < $overlap && !feof($file)) {
                    $part = fread($file, $overlap - strlen($existing));
                    if ($part === false) {
                        break;
                    }
                    $existing .= $part;
                }
                if (!hash_equals(substr($chunk, 0, $overlap), $existing)) {
                    return ['ok' => false, 'conflict' => true, 'restart' => true, 'received' => 0,
                        'error' => 'Retried chunk differs from the staged bytes.'];
                }
            }
            if ($overlap < $chunkLength) {
                fseek($file, $received);
                $written = fwrite($file, substr($chunk, $overlap));
                if ($written !== $chunkLength - $overlap) {
                    return ['ok' => false, 'error' => 'Could not write the upload chunk completely.'];
                }
                fflush($file);
            }
            $stat = fstat($file);
            $received = (int)($stat['size'] ?? 0);
            fclose($file);
            $file = null;

            if ($received === $expectedLength) {
                $result = self::finishUpload($serviceId, $safeName, $path, -1, $expectedLength);
                return !empty($result['ok']) ? $result + ['complete' => true, 'received' => $received] : $result;
            }
            return ['ok' => true, 'complete' => false, 'received' => $received];
        } finally {
            if (is_resource($file)) {
                fclose($file);
            }
            flock($lock, LOCK_UN);
            fclose($lock);
        }
    }

    /** Decodes a WAF-friendly JSON/base64 chunk before passing it to the shared staging path. */
    public static function uploadChunkJson(array $b): array
    {
        $serviceId = $b['service_id'] ?? null;
        $name = $b['name'] ?? null;
        $uploadId = $b['upload_id'] ?? null;
        $offset = $b['offset'] ?? null;
        $expectedLength = $b['expected_bytes'] ?? null;
        $encoded = $b['chunk'] ?? null;
        if (!is_int($serviceId) || !is_string($name) || !is_string($uploadId)
            || !is_int($offset) || !is_int($expectedLength) || !is_string($encoded)
            || strlen($encoded) > 4 * (int)ceil(self::JSON_UPLOAD_CHUNK_BYTES / 3)) {
            return ['ok' => false, 'error' => 'Invalid JSON upload chunk.'];
        }
        $chunk = base64_decode($encoded, true);
        if (!is_string($chunk) || strlen($chunk) > self::JSON_UPLOAD_CHUNK_BYTES
            || !hash_equals($encoded, base64_encode($chunk))) {
            return ['ok' => false, 'error' => 'Invalid base64 upload chunk.'];
        }
        return self::uploadChunk($serviceId, $name, $uploadId, $offset, $expectedLength, $chunk, strlen($chunk));
    }
}
