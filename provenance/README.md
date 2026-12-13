# provenance/

Receipts, not archives.

The authoring transcripts, rejected candidates and editor sessions stay offline
and private. What lives here is the proof that they existed and have not changed:

```
provenance/archive-fingerprint.json   one file per archive snapshot
```

Generate it with:

```bash
python3 tools/fingerprint_archive.py /path/to/archive \
  --out provenance/archive-fingerprint.json
```

Commit the fingerprint. Never commit the archive itself, and never copy it into
`benchmark/`: it contains the answers.

The fingerprint records, for every file, its size, modification time and
SHA-256, plus one combined hash for the archive. That is enough to show a
reviewer which files existed at freeze time, and to show that a later copy is or
is not the same material.

See `docs/provenance.md` for what the construction record should contain.
