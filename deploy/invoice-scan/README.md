# Invoice PDF scan: deploy pieces (owner decision D2; docs/agency-invoice-scan.md)

**Repository only. Installing any of this on a server is a deployment step that needs its own owner go.**

| File | Installed as |
|---|---|
| `hyperchat-invoice-scan-step` | `/usr/local/libexec/hyperchat-invoice-scan-step` root:root 0755 |
| `pdf_check.py` | `/usr/local/lib/hyperchat-invscan/pdf_check.py` root:root 0644 |
| `sudoers` | `/etc/sudoers.d/hyperchat-invoice-scan` root:root 0440 (`visudo -cf` first) |
| `tmpfiles.conf` | `/etc/tmpfiles.d/hyperchat-invoice-scan.conf`, then `systemd-tmpfiles --create` |
| `../systemd/hyperchat[-prod]-invscan.{service,timer}` | `/etc/systemd/system/` |
| `../invscan.env.example` | `/etc/hyperchat[-prod]-invscan/invscan.env` root:hyperchat[-prod]-invscan 0640 |

## Packages (Ubuntu 26.04, as on the VPS)

`qpdf` (Apache-2.0), `python3-pikepdf` (MPL-2.0), `clamav` and `clamav-freshclam` (GPL-2.0, run as separate programs,
never linked), `sudo` (sudo-rs 0.2.13 on 26.04). Nothing else: no Ghostscript, PyMuPDF, Docker or clamd.

## Users and groups

- `hyperchat-invscan` / `hyperchat-prod-invscan`: system users in their own group only. The orchestrators: their own
  release tree `/opt/<user>` (deploy/tools/release-trees.sh), env file, pg_ident row to `hyperchat_invoice_scan`.
- `hyperchat-pdfcheck` / `hyperchat-prod-pdfcheck`: system users in their own group only, no login, no home, no
  pg_ident row. The sandbox users the launcher runs each step as.

## Install order (when the owner says go)

1. Packages; `freshclam` once, then confirm `sigtool --info /var/lib/clamav/daily.c[lv]d` shows a build time under
   24 h. Check free RAM: a clamscan run loads the full signature set (about 1.2 GiB peak), and DEV and production share
   the host.
2. Users and groups; `deploy/postgres/roles.sql` (the role) and the pg_ident rows; then migration 0077.
3. pdf_check, the launcher, tmpfiles, sudoers.
4. The release tree, env file (`HYPERCHAT_INVOICE_SCAN_ENABLED=false` first), units, then `deploy/check_isolation.sh`.
5. One disabled run (`systemctl start hyperchat-invscan.service`: it prints `disabled`), then enable the scan, then the
   timer.

## Known gap at the time of writing (2026-12-05)

Ubuntu's `clamav` is 1.5.4 on both 24.04 and 26.04. Upstream fixed CVE-2026-76417 (OLE2 recursion) in 1.5.5 on
2026-11-18. The launcher passes `--scan-ole2=no` because only PDFs are accepted, but that is not claimed to close the
gap. Re-check `apt policy clamav` before installing.
