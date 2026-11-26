# SimpleFTP

**A small, no-nonsense FTP / FTPS client with a two-pane GUI.**
Version 0.0.1. Made by **KartoffelOger**.

![SimpleFTP: your computer on the left, the server on the right, the transfer queue below](docs/screenshot.png)

SimpleFTP is a single Python file. It needs nothing beyond Python and Tk: no `pip install`,
no build step. Download it and run it.

---

## Features

### Connecting
- Log in with a username and password, or **anonymously**
- Paste a full address like `ftp://user@host:2121/some/folder` into the Host field
- **Passive** or **active** mode, switchable while connected
- **FTPS** (FTP over TLS) with certificate checking, plus a switch for self-signed certificates
- **Reconnects automatically** when the server drops an idle connection
- **Bookmarks** for your servers (passwords are never saved)

### Browsing
- Your computer on the left, the server on the right
- Sort by name, size or date; double-click to open folders
- Create, rename and delete files and folders on both sides
- Drag and drop between the panes, a right-click menu, and keyboard shortcuts

### Transferring
- Upload and download single files or **whole folders**
- A **transfer queue** with progress, speed, time remaining and "file x of y"
- **Resume** interrupted transfers instead of starting over
- Choose what happens when a file already exists: resume, skip, or overwrite
- **Binary** or **ASCII** transfer type
- **Cancel** the current file or the whole queue
- Keep browsing while files transfer: transfers run on their own connection
- A **log** of every FTP command and server reply (passwords hidden)

---

## Installation

You need **Python 3.10 or newer** with **Tk**.

| System | Install |
|---|---|
| Arch / CachyOS / Manjaro | `sudo pacman -S --needed python tk` |
| Debian / Ubuntu / Mint | `sudo apt install python3 python3-tk` |
| Fedora | `sudo dnf install python3 python3-tkinter` |
| Windows | Python from [python.org](https://www.python.org/downloads/) (Tk is included) |
| macOS | Python from [python.org](https://www.python.org/downloads/) (Tk is included) |

Then download `simpleftp.py` and run it:

```bash
python3 simpleftp.py
```

On Windows you can double-click the file, or run `py simpleftp.py`.

If the interface looks tiny on a high-resolution screen:

```bash
python3 simpleftp.py --scale 1.5
```

### Optional: add it to your Linux app menu

```bash
mkdir -p ~/.local/bin ~/.local/share/applications
cp simpleftp.py ~/.local/bin/simpleftp && chmod +x ~/.local/bin/simpleftp
cat > ~/.local/share/applications/simpleftp.desktop <<EOF
[Desktop Entry]
Type=Application
Name=SimpleFTP
Comment=FTP / FTPS client
Exec=$HOME/.local/bin/simpleftp
Icon=folder-remote
Terminal=false
Categories=Network;FileTransfer;
EOF
```

---

## Usage

1. Enter the server's **Host**, **Port**, **User** and **Password**, or tick **Anonymous**.
2. Click **Connect**.
3. Select files on either side and click **Upload →** or **← Download**, drag them across,
   or double-click a file.
4. Watch progress in the **Transfers** tab at the bottom.

### Keyboard shortcuts

| Key | Action |
|---|---|
| Double-click / Enter | Open folder, or transfer file |
| Backspace | Go up one folder |
| F5 | Refresh |
| F2 | Rename |
| Delete | Delete |
| Ctrl+A | Select all |
| Right-click | More actions |
| Ctrl+Q | Quit |

### Example: Nintendo 3DS with ftpd

1. Start **ftpd** on the 3DS. The top screen shows its IP address and port (usually `5000`).
2. Open ftpd's settings menu and check the **User** and **Password** fields.
3. In SimpleFTP, enter the IP as the host and `5000` as the port.
   - If ftpd has a user set: enter that user and password.
   - If not: untick *Anonymous*, enter any username (e.g. `3ds`) and leave the password blank.
4. Keep the 3DS lid open while transferring. The WiFi turns off when it sleeps.

---

## Troubleshooting

| Message | What it means |
|---|---|
| **No route to host** | Your computer can't reach that address at all. Check the IP, that both devices are on the same network (not a guest network), and that the device is awake. |
| **Connection refused** | The device is reachable but nothing is listening on that port. Check the port number and that the FTP server is running. |
| **530 / 502 … user** | The server rejected the username or password. |
| **Listing failed** after connecting | Usually a passive/active mode problem. Toggle **Passive mode** and try again. |
| **Certificate could not be verified** | The server uses a self-signed certificate. If you trust it, untick **Verify certificate**. |

The **Log** tab shows exactly what was sent and what the server answered.

---

## Good to know

- **Plain FTP is not encrypted.** Your password and files travel in clear text. Use FTPS when
  the server supports it.
- **SFTP is not supported.** Despite the name, SFTP is a different protocol that runs over SSH.
- **Active mode** usually doesn't work from behind a home router. Keep Passive on unless a
  server needs active mode.
- **"Skip same size"** compares file sizes only. A file that changed but kept its exact size is skipped.
- **Bookmarks** are stored in `~/.config/simpleftp/bookmarks.json`, without passwords.

---

## How it works

| Part | Job |
|---|---|
| `FTPSession` | Talks FTP through Python's built-in `ftplib`. Handles listings (MLSD, with a LIST fallback for older servers), resume, ASCII line endings, FTPS and reconnecting. |
| `TransferManager` | Runs the upload/download queue on its own thread with its own connection. Folders are expanded into their contents when their turn comes. |
| GUI (Tkinter) | Network work happens on background threads, which hand results back to the window through a queue, so the window never freezes. |

---

Made by **KartoffelOger**.
