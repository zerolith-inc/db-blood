# Object storage for Blood

This package supplies the shareable `Objects` service. It depends on the Blood standard library, `xml` and libcurl. Run `blood test --engine native pkg/objectstore` from the workspace root (or `blood pkg lock && blood test --engine native` in a standalone copy).

- Provide `LocalObjects` with `std.sys.Fs` for filesystem paths. Serialize local publishers with a directory lock across the read, comparison and durable replacement. Range reads require a regular file with a single link. Directory enumeration belongs to the caller so it can check raw names and file types.
- Provide `Curl` and `LoopbackS3(port, bucket, limit)` for anonymous path-style access to a trusted S3-compatible endpoint on 127.0.0.1. Bucket names and keys accept ASCII letters, numbers, hyphens and underscores. Keys may also contain slashes. The limit bounds object sizes in bytes. `list` returns one ordered page of up to 64 keys and an opaque continuation token. An empty token marks the end.
- `get` reads the full object. `read_range(key, offset, length)` requires the exact interval and reports the full extent and an opaque version. Compare both across reads. A zero length probes metadata with no payload. On S3 this uses HEAD. Nonempty ranges require HTTP 206, a matching Content-Range and a strong ETag.
- `versioned` returns bytes and a validator from one read. Call `publish` with that validator to replace a matching object or with an empty string to create an absent object. A false result means the precondition failed. An I/O error can follow a completed write. Verify the bytes independently before reusing an existing key.
- `cancel` stops active and future curl requests process-wide during shutdown. It has no effect on filesystem reads.
