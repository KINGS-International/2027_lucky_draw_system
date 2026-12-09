# KINGS Glittering Night Lucky Draw

## Event operation

1. Open `https://YOUR_DOMAIN/admin` and sign in on the Lucky Draw login page. The administrator can create or disable draw operator accounts in **Setup → Users**. Operators can prepare and run the draw. User management and Live Event reset require the administrator.
2. In **Live Event → Setup → Staff**, import an `.xlsx` whose first visible worksheet has **Name**, **Department**, and **Campus** headers. **Employee ID** is optional. Use one row per employee and keep duplicate names on separate rows if they belong to different people. An Excel CSV UTF-8 file also works.
3. In **Setup → Prizes**, add prizes individually or choose an Excel or CSV file with a **Prize Name** column and select **Import prizes**. Imports append unique names to the queue and skip duplicates. A prize name is awarded once per event. In **Setup → Music**, upload up to four local MP3s. Each spin starts the next song from the beginning. If a spin runs through the end of a track, the playlist advances and loops. Without MP3s, each spin uses a built-in instrumental.
4. Turn on **Stage View** and press **Start Draw** (or **Space**) to fill the empty machine and draw one eligible staff member. Select **Skip loading** to fill the machine immediately and begin the countdown. Staff balls spin inside the circle and exit through the outlet and ramp. The last five are shown at a slower pace. The staff celebration fanfare loops until you select **Spin Prize**. Prize balls mix for 10 seconds, then the selected ball leaves through the outlet and lands on the ramp. Each remaining prize name has an equal chance. The prize celebration fanfare loops until you select **Continue**.
5. Share `https://YOUR_DOMAIN/winners` or choose **Winners Dashboard → Open Winners Dashboard** in the app. Anyone who can open the link can view winner names, awarded prizes and the remaining prize list without signing in. Staff IDs, campuses, departments and the full roster remain in the signed-in draw app. On the second screen, click **Fullscreen**.

**Rehearsal** is local to the browser and has a 400-person sample roster. Switch to **Live Event** for the shared server data. Operate the draw from one signed-in screen. In **Setup → Music → Celebration song**, optionally choose an MP3 to loop during both celebrations. The MP3 is saved in the browser on the device that runs the draw.

Live drawn staff, reserved prizes and winners are recorded in SQLite. Staff who win are excluded from later prizes. The database enforces a unique winner record per staff ID. You can use the same Excel file to load your roster before the first award. Enter and rehearse the real workflow before the party with sample data.

## Replace an app behind an existing HTTPS domain

Keep the existing reverse proxy and TLS certificate. Stop the old app on port `5173` using its service manager, then run this command from the new project directory:

```bash
sudo bash deploy/install.sh --existing-proxy --bind 172.20.4.100:5173
```

Set `--bind` to the host and port the existing proxy forwards to. If it forwards to `127.0.0.1:5173`, omit `--bind`. Bind to a private IP only when the existing proxy requires it. Use the existing HTTPS domain for sign-in and verify that it forwards `/admin`, `/login`, `/winners`, and `/api/` to the app. The installer checks those pages directly on the configured address.

This mode sets up the KINGS Lucky Draw systemd service, Python dependencies, and SQLite database. The same command can update this service while preserving its SQLite data and credentials. A previous Lucky Draw application can use a different data format. Keep a backup of the old app and its data before replacing it. The new database starts empty on a first install, ready for staff and prize setup.

Get the administrator credentials with `sudo grep '^KINGS_ADMIN_' /etc/kings-lucky-draw.env`.

For a private LAN without HTTPS, explicitly enable HTTP sign-in on the private IP and port:

```bash
sudo bash deploy/install.sh --existing-proxy --bind 172.20.4.100:5173 --allow-lan-http
```

Open `http://172.20.4.100:5173/admin` from the private network. Each operator signs in with their own account. HTTP does not encrypt credentials or session cookies in transit. Use dedicated Lucky Draw passwords on the trusted event network. Keep the flag on subsequent installs while LAN sign-in is needed. Rerun without the flag to turn it off.

## Install on Ubuntu with a new Nginx site

Use an Ubuntu server with systemd. Point the draw hostname's public DNS at the server and allow inbound TCP ports 80 and 443 for HTTPS and Let's Encrypt validation. Use a dedicated hostname, and leave the internal port 8097 available for Gunicorn.

From the project directory, replace the example domain and email, then run:

```bash
sudo bash deploy/install.sh --domain draw.example.com --email it@example.com
```

The installer installs Nginx, Certbot, Python, Gunicorn, and the SQLite tools. It starts the draw service at boot, initializes the database, and enables automatic HTTPS renewal. The installer checks both HTTPS pages before reporting success.

Open `https://draw.example.com/admin` to sign in and run the draw. Open `https://draw.example.com/winners` on the display computer. Recover the administrator credentials on the server with `sudo grep '^KINGS_ADMIN_' /etc/kings-lucky-draw.env`.

To update, pull the latest code or unpack the new release. Rerun the same installer command with the same domain. The service restarts and keeps the existing database and credentials. Schedule updates between draws. Use `sudo journalctl -u kings-lucky-draw -n 50` for service logs.

## Data and backup

The database lives at `/var/lib/kings-lucky-draw/draw.sqlite3` by default. Back up the live database with the SQLite backup API or CLI so that committed WAL data is included. A JSON backup can be downloaded in **Setup → Backup**.

After testing, open **Setup → Backup → Clear event data** to delete staff, prizes and winners from the selected mode. Finish any in-progress draw first. In a hosted Live Event, re-enter the admin password. In Rehearsal or standalone mode, choose a reset password on the first reset and use it for subsequent resets in that browser and mode. Take a SQLite backup before clearing a hosted event you may need to recover.

For a rehearsal without a server, open the bundled HTML in Brave or Chrome. **Winners → Open live display** opens a second view that reads the same browser's draw data. On a second computer, open the server's read-only board instead. Use the HTTPS admin page for shared live operation.
