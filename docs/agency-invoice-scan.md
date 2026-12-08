# Agency invoice PDF scan (owner decision D2, 2026-12-05; migration 0077)

An agency's invoice PDF is uploaded to the private invoice store's quarantine prefix (0074). Nothing serves it, and no
admin can review the invoice, until this pipeline has stored a PASS. Everything fails closed: the document stays
quarantined unless every step returns an explicit pass.

## Pipeline

`python -m app.agency.invoice_scan` (one pass per start; `hyperchat[-prod]-invscan.timer`, every 5 minutes), as its own
OS user `hyperchat[-prod]-invscan` and database role `hyperchat_invoice_scan` (EXECUTE on two definers, no table
access). Off unless `HYPERCHAT_INVOICE_SCAN_ENABLED=true`. For each claimed invoice, one document at a time:

1. **Claim** (`agency_invoice_scan_next`): the oldest submitted invoice whose document is quarantined, with fewer than 5
   attempts and none in the last 15 minutes (`FOR UPDATE SKIP LOCKED`). A pending attempt older than 30 minutes is
   recorded as `retry` / `abandoned` first.
2. **Read** the quarantined object (at most 5 MiB, 0074's cap) and require its SHA-256 to equal the invoice's.
3. **Pre-checks** (no parser): not empty, at most 5 MiB, `%PDF-` at byte 0, `%%EOF` in the last KiB.
4. **Signatures**: the ClamAV daily database's build time, from its CVD/CLD header, within 24 h (and not more than 1 h
   ahead). freshclam leaves no marker on a run that finds nothing new, so the publisher's build time is the freshness
   evidence; the database checks the same bound again.
5. **Structure** (`deploy/invoice-scan/pdf_check.py`: `qpdf --check` plus a pikepdf walk over every object and its direct
   children) and **malware** (`clamscan --scan-ole2=no`), each through the root launcher
   (`sudo -n /usr/local/libexec/hyperchat-invoice-scan-step structure|malware`, the bytes on stdin; no other argument) in a
   transient systemd unit as `hyperchat[-prod]-pdfcheck`: no network (PrivateNetwork, IPAddressDeny, AF_UNIX only),
   read-only system, no /opt, /srv or secrets, the one file read-only at `/scan/input.pdf`, the signature database
   read-only, a private /tmp, memory and time caps (512M / 90 s, 1600M / 180 s), one document at a time on the host.
6. **Store, then record**: on PASS the exact scanned bytes are written to the clean key first, then
   `agency_invoice_scan_result` records the verdict. The database checks the evidence itself (SHA-256, structure
   verdict pass, malware clean, signatures fresh) before it moves the document to `clean`; otherwise it records
   `retry` / `evidence_refused` and nothing moves. A failure between the two leaves an unserved clean copy.

Rejected: encryption or a password, a qpdf error or warning (a damaged file qpdf had to repair), a parse error, more
than 100 pages or 20 000 objects, no pages, any of `/JavaScript /JS /OpenAction /Launch /EmbeddedFile(s) /EF /AA /XFA
/RichMedia(Execute)` as a key, an action `/S` that runs, submits, imports or leaves the document, an annotation
`/Subtype` that plays media or embeds 3D or files, ClamAV FOUND. `/URI` is flagged for the reviewer only (the admin
invoice list shows it), as D2 decides.

### Retry or reject

- **Retry** (the document stays quarantined; at most 5 attempts, 15 minutes apart): anything that fails before a step
  runs. Store or database down, the object missing (nothing was examined: a wrong bucket looks the same), the
  launcher refused or its lock busy for 4 minutes, no unit started (no `Finished with result` line), or systemd's own
  setup codes 200-243. Stale or missing signatures stop a pass before it claims anything, so a host-wide fault does
  not use up the attempts; an attempt can still meet one if the bound passes mid-run.
- **Reject** (final; the document becomes `rejected` and never returns): the document changed or fails a pre-check, or a started step does anything but pass (a reject verdict, FOUND, a timeout, an OOM kill, a crash, a
  non-zero exit, unparseable output). A rejected document's invoice stays `submitted`; an admin rejects it, which
  releases its reservation.
- After 5 retries the invoice stays quarantined and unclaimed until an admin rejects it. There is no re-queue: the
  agency then submits again with a new invoice number and document (both stay used, 0074).

Logs and evidence carry reason codes, ids, versions and the signature name only, never document content.

## Why the pieces are shaped this way

- **sudo and NoNewPrivileges**: the orchestrator unit cannot set NoNewPrivileges (nor ProtectKernel*, PrivateDevices
  and the other options that imply it), because its one sudo call needs setuid. It never parses a document itself.
- **Bytes on stdin, a root-only work directory**: a process started by sudo stays in the calling unit's mount
  namespace, which ProtectSystem=strict makes read-only. So the launcher writes only
  `/var/lib/hyperchat-invoice-scan-work` (root 0700, created by `deploy/invoice-scan/tmpfiles.conf`, the one
  `ReadWritePaths` of the unit). It never opens, links or binds a path the orchestrator owns, so there is no symlink
  or hard-link race, and the orchestrator keeps its own group only (RG-1).
- **The environment from SUDO_USER**: DEV's orchestrator can only run DEV's sandbox user, never production's.
- **sudo-rs**: Ubuntu 26.04's sudo is sudo-rs 0.2.13, which accepts this file (tested). `deploy/invoice-scan/sudoers`
  has no `Defaults` line: env_reset on and setenv off are the defaults in both implementations, and sudo-rs 0.2.2
  (Ubuntu 24.04's package) could not parse a per-user Defaults list. 0.2.2 also refused the rule itself; which
  version first accepts it was not established. Use 26.04's sudo-rs or classic sudo.

## Not in the pipeline (D2)

No rendering or rasterising on the VPS; no Ghostscript, PyMuPDF (AGPL), Docker or VirusTotal. No resident clamd.

## Installing

Shipped in the repository only. Installing qpdf, python3-pikepdf, ClamAV, the users, the launcher, the sudoers file,
the units or the role on any server is a deployment step that needs its own owner go:
`deploy/invoice-scan/README.md`.
