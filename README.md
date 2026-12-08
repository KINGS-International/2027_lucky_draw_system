# KINGS Glittering Night Lucky Draw

## Event operation

1. Sign in to `https://YOUR_DOMAIN/admin` using the admin account.
2. In **Live Event → Setup → Staff**, import an `.xlsx` whose first visible worksheet has **Name**, **Department**, and **Campus** headers. **Employee ID** is optional. Use one row per employee and keep duplicate names on separate rows if they belong to different people. An Excel CSV UTF-8 file also works.
3. Add each prize with a unique name in **Setup → Prizes**. A prize name is awarded once per event. Give distinct prizes different names. In **Setup → Music**, upload up to four local MP3s. The playlist loops automatically during both draws and resumes from its last position. Each winner reveal plays a built-in celebration tune. When there are no MP3s, the built-in instrumental plays during the draws.
4. Turn on **Stage View** and press **Start Draw** (or **Space**) to fill the empty machine and draw one eligible staff member. Staff balls spin inside the circle and exit through the outlet and ramp. The last named ball is revealed in the center. Press **Spin Prize** (or **Space**) to use the matching glass machine for prize balls. Each remaining prize name has an equal chance. The selected prize ball leaves through the outlet and lands on the ramp. Then the full-screen celebration shows both the winner and their prize. Choose **Continue** to return to the stage.
5. Choose **Winners Dashboard → Open Winners Dashboard** or open `https://YOUR_DOMAIN/winners` on a second browser or projector. Move the board to the second screen and click **Fullscreen**. The board updates automatically with the prize, winner name, department, campus, and remaining prizes. It cycles through pages without scrolling.

**Rehearsal** is local to the browser and has a 400-person sample roster. Switch to **Live Event** for the shared server data. While hosting the event, operate the draw from one admin screen. A second screen can use the read-only winners account.

Live drawn staff, reserved prizes and winners are recorded in SQLite. Staff who win are excluded from later prizes. The database enforces a unique winner record per staff ID. You can use the same Excel file to load your roster before the first award. Enter and rehearse the real workflow before the party with sample data.

## Replace an app behind an existing HTTPS domain

Keep the existing reverse proxy and TLS certificate. Stop the old app on port `5173` using its service manager, then run this command from the new project directory:

```bash
sudo bash deploy/install.sh --existing-proxy --bind 172.20.4.100:5173
```

Set `--bind` to the host and port the existing proxy forwards to. If it forwards to `127.0.0.1:5173`, omit `--bind`. Bind to a private IP only when the existing proxy requires it. Use the existing HTTPS domain for sign-in and verify that it forwards `/admin`, `/winners`, and `/api/` to the app. The installer checks both login pages directly on the configured address.

This mode sets up the KINGS Lucky Draw systemd service, Python dependencies, and SQLite database. The same command can update this service while preserving its SQLite data and credentials. A previous Lucky Draw application can use a different data format. Keep a backup of the old app and its data before replacing it. The new database starts empty on a first install, ready for staff and prize setup.

Get the generated admin and read-only viewer credentials with `sudo cat /etc/kings-lucky-draw.env`.

## Install on Ubuntu with a new Nginx site

Use an Ubuntu server with systemd. Point the draw hostname's public DNS at the server and allow inbound TCP ports 80 and 443 for HTTPS and Let's Encrypt validation. Use a dedicated hostname, and leave the internal port 8097 available for Gunicorn.

From the project directory, replace the example domain and email, then run:

```bash
sudo bash deploy/install.sh --domain draw.example.com --email it@example.com
```

The installer installs Nginx, Certbot, Python, Gunicorn, and the SQLite tools. It starts the draw service at boot, initializes the database, and enables automatic HTTPS renewal. The installer checks both HTTPS pages before reporting success.

Open `https://draw.example.com/admin` to run the draw. Open `https://draw.example.com/winners` on the display computer. Recover the generated admin and read-only viewer credentials on the server with `sudo cat /etc/kings-lucky-draw.env`. Store them privately.

To update, pull the latest code or unpack the new release. Rerun the same installer command with the same domain. The service restarts and keeps the existing database and credentials. Schedule updates between draws. Use `sudo journalctl -u kings-lucky-draw -n 50` for service logs.

## Data and backup

The database lives at `/var/lib/kings-lucky-draw/draw.sqlite3` by default. Back up the live database with the SQLite backup API or CLI so that committed WAL data is included. A JSON backup can be downloaded in **Setup → Backup**. Live reset and JSON restore are disabled in the web interface to preserve the draw history.

For a rehearsal without a server, open the bundled HTML in Brave or Chrome. **Winners → Open live display** opens a second view that reads the same browser's draw data. On a second computer, open the server's read-only board instead. Use the HTTPS admin page for shared live operation.
