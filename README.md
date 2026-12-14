# Butlarr

Butlarr audits a media library against a strict standard: HEVC video, English AC3
audio, forced English subtitles only, no HDR. It is **read-only**: it reports which
files break the standard and what would fix them, but it does not change any file.

## Install on Unraid

1. Open the Unraid terminal (the `>_` icon) and download the template:

   ```bash
   wget -O /boot/config/plugins/dockerMan/templates-user/my-butlarr.xml https://raw.githubusercontent.com/mercuryvapors/butlarr/main/unraid/butlarr.xml
   ```

2. Go to **Docker → Add Container** and pick **butlarr** from the template list.
3. Set a **Web UI Password**, check that the **TV Shows** and **Movies** paths match
   your shares, and click **Apply**.
4. Open `http://<unraid-ip>:8181`. Settings are saved to
   `/mnt/user/appdata/butlarr/config.yaml`.

## Updating

Every push to `main` builds a new image at `ghcr.io/mercuryvapors/butlarr:latest`
(see the **Actions** tab). On Unraid, click **Check for Updates** on the Docker tab,
then **apply update** on butlarr. Your settings and audit results in appdata are kept.

## Command line

Inside the container (Unraid: click the butlarr icon → **Console**):

```bash
python /app/butlarr.py audit --limit 100   # scan (read-only)
python /app/butlarr.py report              # summary of the last audit
```

## Files

| File | What it is |
| --- | --- |
| `butlarr.py` | Scanner and command line |
| `butlarr_web.py`, `templates/` | Web UI |
| `config.example.yaml` | Default settings, copied to `/config/config.yaml` on first start |
| `entrypoint.sh` | Makes `/config` writable, then runs the app as `PUID:PGID` (99:100) |
| `unraid/butlarr.xml` | Unraid container template |
| `.github/workflows/docker.yml` | Builds, tests and publishes the image |
