# Vendored front-end assets

Self-hosted, pinned copies of third-party assets (M4-S1). No page loads anything from a CDN.
Each file was downloaded over HTTPS from jsDelivr's npm mirror for the exact version below, and its
SHA-256 was cross-checked against the hash published by jsDelivr's package metadata API
(`https://data.jsdelivr.com/v1/packages/npm/<pkg>@<version>?structure=flat`). Files are unmodified.

To upgrade: download the new exact version into a new folder, verify the hash the same way,
update the `<link>`/`<script>` paths in `templates/base.html` and `templates/auth_base.html`,
then update this table and delete the old folder.

| File | Package / version | Source URL | SHA-256 |
|---|---|---|---|
| `bootstrap-5.3.9/css/bootstrap.min.css` | bootstrap 5.3.9 | https://cdn.jsdelivr.net/npm/bootstrap@5.3.9/dist/css/bootstrap.min.css | `9caac977a0af0c2229abd397eee3345899c4020da2a1a0b711c1cc543fe3719d` |
| `bootstrap-5.3.9/js/bootstrap.bundle.min.js` | bootstrap 5.3.9 (includes Popper) | https://cdn.jsdelivr.net/npm/bootstrap@5.3.9/dist/js/bootstrap.bundle.min.js | `4ad2ad30a7df1fa0a615c4cfeb1aeffbe92019a8dff0262c99464acbd56dca5c` |
| `bootstrap-icons-1.13.2/bootstrap-icons.min.css` | bootstrap-icons 1.13.2 | https://cdn.jsdelivr.net/npm/bootstrap-icons@1.13.2/font/bootstrap-icons.min.css | `79c99c1a1e0e937f808a58165728b7ed00800f02ef5efcfcd10dfe71464e675d` |
| `bootstrap-icons-1.13.2/fonts/bootstrap-icons.woff2` | bootstrap-icons 1.13.2 | https://cdn.jsdelivr.net/npm/bootstrap-icons@1.13.2/font/fonts/bootstrap-icons.woff2 | `2b7689746f87e0beeae25338bc021dd2515c2f6f003f3d3d064d878d380b2150` |
| `bootstrap-icons-1.13.2/fonts/bootstrap-icons.woff` | bootstrap-icons 1.13.2 | https://cdn.jsdelivr.net/npm/bootstrap-icons@1.13.2/font/fonts/bootstrap-icons.woff | `24929e8a44da027588f833d4e82240ee734bd65bf962b08b0545af58a9ce80fa` |
| `chartjs-4.6.3/chart.umd.min.js` | chart.js 4.6.3 (UMD build) | https://cdn.jsdelivr.net/npm/chart.js@4.6.3/dist/chart.umd.min.js | `aa7281a46b2bee72d57d87f710ff7d4e085b6c44681b0eb79556dd2513c96ea8` |

Notes:
- The minified Bootstrap and Chart.js files end with a `sourceMappingURL` comment. The `.map` files
  are not vendored; browsers only request them when DevTools is open (a harmless local 404).
- Licenses: Bootstrap and Bootstrap Icons are MIT; Chart.js is MIT.
