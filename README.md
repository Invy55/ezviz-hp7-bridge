<h3 align="center">EZVIZ HP7 Bridge</h3>

<div align="center">

  ![Status](https://img.shields.io/badge/status-active-success)
  ![Docker](https://img.shields.io/badge/docker-amd64%20%7C%20arm64-2496ED)
  ![Frigate](https://img.shields.io/badge/Frigate-two--way%20audio-blue)
  ![Privacy](https://img.shields.io/badge/data-local_only-important)
  [![Docker image](https://github.com/invy55/ezviz-hp7-bridge/actions/workflows/docker.yml/badge.svg)](https://github.com/invy55/ezviz-hp7-bridge/actions/workflows/docker.yml)
  [![GitHub Issues](https://img.shields.io/github/issues/invy55/ezviz-hp7-bridge)](https://github.com/invy55/ezviz-hp7-bridge/issues)
  [![GitHub Pull Requests](https://img.shields.io/github/issues-pr/invy55/ezviz-hp7-bridge)](https://github.com/invy55/ezviz-hp7-bridge/pulls)

</div>

<p align="center">Turns the EZVIZ HP7 video doorbell into a local RTSP camera with two-way audio, ready for Frigate.</p>

---

## 📝 Table of Contents
- [About](#about)
- [Getting Started](#getting_started)
- [Frigate](#frigate)
- [Configuration](#configuration)
- [Helpers](#helpers)
- [How It Works](#how_it_works)
- [Third-party Libraries](#third_party)
- [Troubleshooting](#troubleshooting)
- [Notes and Limits](#notes)
- [AI Disclosure](#ai)
- [Support Me](#supportme)
- [Disclaimer](#disclaimer)

---

## 🧐 About <a name = "about"></a>

**EZVIZ HP7 Bridge** is a small Docker container that makes the HP7 doorbell look like a regular **RTSP camera**, the kind Frigate, go2rtc, Home Assistant and pretty much any NVR understand. It works **entirely on your LAN**: the doorbell is talked to directly over its local port, with no EZVIZ cloud in the loop and no app running anywhere.

The special part is **talk-back**. The bridge also offers an **ONVIF audio backchannel**, the standard way for a viewer to send audio *to* a camera. So in Frigate you press the microphone button, speak, and it comes out of the doorbell speaker.

Once running, you get:

- **Two streams** — `main` in 4K for recording and `sub` in 720p for detection, both H.264 with AAC audio
- **Two-way audio** — talk through the doorbell speaker from Frigate's live view
- **On demand** — the doorbell is only streaming while someone (or a system like Frigate's motion detection) is watching
- **Fast start** — a new viewer gets a picture right away instead of waiting for the next full frame
- **Device helpers** — check the doorbell's info, change video quality, reboot it, all from inside the container

> [!NOTE]
> Why not just use go2rtc? go2rtc can *use* a camera's backchannel, but it can't *offer* one on the RTSP streams it serves. This bridge serves the stream with GStreamer's `gst-rtsp-server`, which can.

---

## 🏁 Getting Started <a name = "getting_started"></a>

### ✅ Requirements

- **Docker** with compose, on amd64 or arm64 (a Raspberry Pi can work)
- **A route to the doorbell** — see below, this is the only fiddly part
- **Your EZVIZ account** — only once, to fetch the doorbell's device code
- **Internet to download the image** — once it's running, the bridge itself never needs internet

### 🛜 Reaching the doorbell

The outdoor station isn't on your home network directly. It sits on a private wire behind the **indoor screen**, always at `192.168.99.151`, and the screen forwards traffic to it. So the machine running the bridge needs a route to it through the screen:

```shell
$ sudo ip route add 192.168.99.0/24 via <SCREEN_IP>
```

Replace `<SCREEN_IP>` with the indoor screen's address on your network. This route is lost on reboot, so make it permanent the way your system prefers (NetworkManager, netplan, `/etc/network/interfaces`, a cronjob, systemd, ...).

> [!WARNING]
> The indoor screen **blocks any IP that port-scans it**, and the block lasts. Don't point `nmap` or similar tools at it. The bridge only ever uses port 8000. If your machine got blocked already, give it a second IP address on the same network and send the route through that one (`src <NEW_IP>` on the `ip route` line, and `LOCAL_IP=<NEW_IP>` in the [configuration](#configuration)).

### 📥 Get the image

A ready-made image for amd64 and arm64 is built by GitHub Actions and published at `ghcr.io/invy55/ezviz-hp7-bridge`. All you need is the compose file:

```shell
$ mkdir ezviz-hp7-bridge && cd ezviz-hp7-bridge
$ curl -O https://raw.githubusercontent.com/invy55/ezviz-hp7-bridge/main/docker-compose.yml
$ docker compose pull
```

`latest` follows the main branch. To stay on a release instead, change the tag in `docker-compose.yml`, e.g. `ghcr.io/invy55/ezviz-hp7-bridge:1.0.0`.

<details>
<summary>Building it yourself</summary>

Clone the repo and build. The two device libraries are downloaded from GitHub during the build, so it needs internet:

```shell
$ git clone https://github.com/invy55/ezviz-hp7-bridge.git && cd ezviz-hp7-bridge
$ docker compose build
```

This builds for the machine you run it on. For both architectures at once:

```shell
$ docker buildx build --platform linux/amd64,linux/arm64 -t ghcr.io/invy55/ezviz-hp7-bridge .
```

</details>

### 🔑 Get the device code

The doorbell uses a **6-character device code** as its local password. It's stored in your EZVIZ account, and `get-code` fetches it once. This is the **only** step that uses the cloud.

The code is saved into the container's own storage (a Docker volume called `ezviz-bridge-data`), with the serial it belongs to. The bridge picks both up from there.

```shell
$ docker compose run --rm ezviz-bridge helper get-code --account you@example.com --region eu
```

It asks for everything in the terminal as it goes:

1. your **EZVIZ password**
2. a **login 2FA code**, only if your account has 2FA on
3. **which device**: it lists the devices on your account by number. The HP7's camera is the one with two serials joined by a dash (`<indoor>-<outdoor>`), and it's already suggested, so just press Enter
4. a **device 2FA code**: EZVIZ always sends one by sms or e-mail before giving out a device code

Then the code is saved and you're done. Already know the serial? Add `--serial <SERIAL>` to skip the list.

### 🚀 Start

```shell
$ docker compose up -d
$ docker logs -f ezviz-bridge
```

Your streams are now at:

| URL | What |
|---|---|
| `rtsp://<HOST>:8554/doorbell` | main: 4K H.264 + AAC 16 kHz mono + talk-back |
| `rtsp://<HOST>:8554/doorbell_sub` | sub: 720p H.264 + AAC 16 kHz mono + talk-back |

A quick check from any machine with ffmpeg:

```shell
$ ffprobe -rtsp_transport tcp rtsp://<HOST>:8554/doorbell
```

> [!WARNING]
> The streams have no password: anyone who can reach this port can watch the doorbell and talk through its speaker. Keep the port inside your home network and don't forward it to the internet.

> [!IMPORTANT]
> Frigate's own go2rtc also listens on **8554**. If the bridge runs on the same machine as Frigate, set `RTSP_PORT` to something else (e.g. `8564`) in `docker-compose.yml` and use that port everywhere below.

---

## 📹 Frigate <a name = "frigate"></a>

Point Frigate's go2rtc at the bridge. A plain `rtsp://` source is enough: go2rtc asks for the backchannel by itself.

```yaml
go2rtc:
  streams:
    doorbell:
      - rtsp://BRIDGE_HOST:8554/doorbell                   # video + audio + talk-back
    doorbell_sub:
      - rtsp://BRIDGE_HOST:8554/doorbell_sub#backchannel=0 # detect only, no talk track
  webrtc:
    candidates:
      - FRIGATE_HOST_IP:8555
      - stun:8555

cameras:
  doorbell:
    ffmpeg:
      output_args:
        record: preset-record-generic-audio-copy           # keep the audio in recordings
      inputs:
        - path: rtsp://127.0.0.1:8554/doorbell             # Frigate's go2rtc restream
          input_args: preset-rtsp-restream
          roles: [record]
        - path: rtsp://127.0.0.1:8554/doorbell_sub
          input_args: preset-rtsp-restream
          roles: [detect]
    live:
      streams:
        Doorbell: doorbell                                 # the stream with talk-back
```

### 🎙️ Making the microphone button work

The button only shows up when the browser is allowed to use the microphone, which needs a couple of things:

- **HTTPS** — browsers only give microphone access on `https://` pages (or `localhost`). Use Frigate's TLS port (8971), or put Frigate behind a reverse proxy with a real certificate. On plain `http://<ip>:5000` the button stays disabled.
- **WebRTC live view** — two-way audio only works in the WebRTC player, not MSE or jsmpeg. Expose Frigate's go2rtc WebRTC port 8555 (tcp and udp) and set `webrtc.candidates` to an address your browser can reach.

The browser and go2rtc agree on the same audio format the bridge expects (PCMU by default), so nothing gets converted along the way. Home Assistant's WebRTC card on the Frigate stream has the same HTTPS requirement.

> [!NOTE]
> The bridge doesn't try to be a full ONVIF camera: there are no ONVIF device services, only the audio backchannel on the RTSP stream. Frigate doesn't need more than that.

---

## ⚙️ Configuration <a name = "configuration"></a>

Everything is set through environment variables in `docker-compose.yml`. The defaults work for a standard setup.

| Variable | Default | What it does |
|---|---|---|
| `DOORBELL_HOST` | `192.168.99.151` | The outdoor station's address, it's always this one behind the screen |
| `LOCAL_IP` | auto | This machine's IP toward the doorbell, found from the route. Set it if you use a second IP |
| `RTSP_PORT` | `8554` | Port the RTSP streams are served on |
| `MOUNTS` | `doorbell=main,doorbell_sub=sub` | Stream names and which doorbell stream each one serves (`main` or `sub`) |
| `BACKCHANNEL_CODEC` | `PCMU` | Talk-back audio format offered to viewers: `PCMU` or `PCMA` |
| `TALK_IDLE_S` | `1.5` | Seconds without talk-back audio before the doorbell speaker is released |
| `FEED_LINGER_S` | `10` | Seconds the doorbell keeps streaming after the last viewer leaves |
| `NO_AUDIO` | off | Set to anything to leave the doorbell's audio out of the streams |
| `LOG_LEVEL` | `INFO` | `DEBUG` for more detail |

<details>
<summary>Advanced: device code and serial</summary>

You normally never touch these: `get-code` saves both, and the bridge finds them on its own.

| Variable | Default | What it does |
|---|---|---|
| `DOORBELL_PASS_FILE` | `/data/device_auth_codes.json` | Where `get-code` saved the device code |
| `DOORBELL_SERIAL` | the one device in that file | Needed only if you saved codes for more than one device |
| `DOORBELL_PASS` | — | The device code itself, instead of the file |
| `BACKUP_DIR` | `/data` | Where `helper quality` keeps its backups |

</details>

---

## 🧰 Helpers <a name = "helpers"></a>

The container comes with a few small tools for the doorbell, all run through the `helper` command. They use the same settings as the bridge. All of them are **LAN only**, except `get-code`.

```shell
$ docker compose exec ezviz-bridge helper info                     # model, firmware, network, clock, video settings
$ docker compose exec ezviz-bridge helper show                     # just the video settings of both streams
$ docker compose exec ezviz-bridge helper quality set main --fps 15
$ docker compose exec ezviz-bridge helper quality set sub --bitrate 768 --iframe 12
$ docker compose exec ezviz-bridge helper reboot                   # dry run: checks it's reachable, doesn't reboot
$ docker compose exec ezviz-bridge helper reboot --yes             # really reboots, offline for about a minute
```

`helper quality set --help` lists every setting and the values the doorbell accepts. Each write:

1. saves a **backup** of the current settings to `/data` first, and refuses to write if it can't
2. changes **only** what you asked for
3. **reads the settings back** to check the doorbell really took them

To undo a change:

```shell
$ docker compose exec ezviz-bridge ls /data
$ docker compose exec ezviz-bridge helper quality restore /data/quality_backup_<TIME>.bin
```

> [!TIP]
> Not sure what a change will do? Add `--dry-run` to `quality set` to see exactly which bytes would change, without writing anything.

> [!NOTE]
> The EZVIZ logo in the picture is burned into the video by the doorbell, and there's no helper for it. iVMS-4200 can turn it off (Remote Config → Image → OSD), and the doorbell remembers it. I haven't looked into how iVMS changes that setting, so you'll need iVMS once for this.

---

## 🔍 How It Works <a name = "how_it_works"></a>

```
doorbell :8000 ──pull_es.py──► H.264 + AAC pieces, each with a timestamp
                                   │  one doorbell session per stream, shared by every viewer
                                   ▼
               video: h264parse ─► RTP        audio: aacparse ─► RTP
                                   │
                         rtsp://<HOST>:8554/doorbell   ◄── go2rtc / Frigate
                                   ▲
       talk-back (PCMU, 8 kHz) ──► decode ─► 16 kHz PCM
                                   │  first audio opens the doorbell speaker, 1.5 s without audio closes it
                                   ▼
                     talk_sink.py (encode to AAC) ──► doorbell speaker
```

- **On demand** — the doorbell starts streaming with the first viewer and stops `FEED_LINGER_S` after the last one leaves. All viewers of a stream share one doorbell session.
- **Fast start** — the bridge keeps the pictures since the last full frame and replays them to each new viewer, so the picture shows up right away. On the main stream a full frame comes every 4 s.
- **Timestamps** — taken from the doorbell's own clocks instead of from when packets arrive, which jitters with the network. That keeps video and audio in sync. There's no ffmpeg in the video path.
- **Talk-back** — the doorbell speaker is only claimed while a viewer sends talk-back audio, and released when none has arrived for `TALK_IDLE_S`, or when they disconnect. So a viewer who never talks, like Frigate's always-on recording, never blocks it. One person talks at a time: whoever starts first keeps the speaker until their audio stops. A microphone left open keeps it too, even when it only picks up silence.
- **Connection drops** — if the doorbell connection breaks, or stays open but sends no video for 20 s, viewers get a clean end of stream and the bridge reconnects to the doorbell, waiting 2 s, then 4, 8, up to 30 s between failed tries. go2rtc and Frigate reconnect by themselves.

<details>
<summary>Files in this repo</summary>

| File | What it does |
|---|---|
| `bridge.py` | The RTSP server: streams, viewers, sharing one doorbell session, talk-back |
| `pull_es.py` | Started by the bridge, one per stream: reads the doorbell and writes timestamped video and audio |
| `pull.py` | Opens the doorbell's live view and turns its packets into standard H.264 and AAC |
| `talk_sink.py` | Started by the bridge while someone talks: encodes their voice and plays it on the doorbell |
| `ezcommon.py` | Settings and the doorbell connection, shared by everything above and by `helpers/` |
| `helpers/` | The `helper` command: `info`, `show`, `quality`, `reboot`, `get-code` |

</details>

<details>
<summary>Testing talk-back without a browser</summary>

To play a sound file through the doorbell speaker via go2rtc:

```shell
$ curl -X POST "http://GO2RTC:1984/api/streams?dst=doorbell&src=ffmpeg:/path/clip.wav%23audio=pcmu%23input=file"
```

The bridge log then shows `backchannel audio started -> opening talk session` and, once the clip ends, `closing talk session`.

</details>

---

## 📦 Third-party Libraries <a name = "third_party"></a>

The doorbell's protocol is handled by two open-source Python libraries. They're **not copied into this repo**: the Dockerfile downloads each at a fixed commit while building, and puts it in the image unchanged, together with its license text (in `/app/lib/licenses/`).

| Package | Source | Commit | License |
|---|---|---|---|
| `pyezvizapi` | [RenierM26/pyEzvizApi](https://github.com/RenierM26/pyEzvizApi) | `2f599e4` | Apache-2.0 |
| `pylocalapi` | [Bobsilvio/ezviz_hp7](https://github.com/Bobsilvio/ezviz_hp7) (`custom_components/ezviz_hp7/pylocalapi`) | `d14de4b` | MIT |

To use a different commit, change `PYEZVIZ_SHA` or `PYLOCAL_SHA` in the Dockerfile and [build the image yourself](#getting_started). `pull.py` relies on a few internal functions of `pylocalapi`, and the build checks that they still exist, so an incompatible commit stops the build with a clear error instead of giving a silently dead stream.

Huge thanks to both authors, this project wouldn't exist without their work.

---

## 🩺 Troubleshooting <a name = "troubleshooting"></a>

Got an `ERR:` message? Look it up below, they're grouped by where they come from. The bits in `<...>` will look different on your setup.

### 🛜 Connection

| Message | What to do |
|---|---|
| `No LOCAL_IP set and no route to <host>` | The machine has no route to the doorbell. Add it as in [Reaching the doorbell](#getting_started), or set `LOCAL_IP` |
| `Cannot bind RTSP port <port>, is something else on it?` | Another program uses that port, often Frigate's go2rtc on 8554. Set `RTSP_PORT` to a free one |
| `Can't read from the doorbell (<error>)` | `helper info`, `helper quality` or `helper reboot` couldn't reach the doorbell or log in. Check the route and the device code. A `login failed` in the message means the code is wrong |
| `Reboot not sent (<error>)` | Same as above: the reboot never reached the doorbell, nothing happened |

### 🔑 Device code and serial

| Message | What to do |
|---|---|
| `No DOORBELL_SERIAL set and <file> doesn't hold exactly one device` | No code saved yet: run [get-code](#getting_started). If you saved codes for several devices, set `DOORBELL_SERIAL` to the doorbell's one |
| `No device code: can't read <file>` | Same: run get-code first |
| `No device code: <file> is not get-code's json file` | The file got damaged. Delete it and run get-code again |
| `No device code for <SERIAL> in <file>` | The file has codes, but not for this serial. Run get-code with `--serial <SERIAL>` |

### ☁️ get-code

| Message | What to do |
|---|---|
| `Can't ask without a terminal` | Run it with `docker compose run`, or `docker compose exec` without `-T` |
| `Can't use <file> (<reason>), not touching it` | The file the code goes into is unreadable or damaged. Fix or delete it, or pick another one with `--out` |
| `<file> is not a get-code json file, not touching it` | Same as above |
| `<file> is not writable` | The code can't be saved there. Use the default `--out`, or a writable file |
| `Login failed: <error>` | Wrong e-mail, password, login 2FA code or region (`--region`, default `eu`) |
| `Could not list devices: <error>` | EZVIZ refused the request. The reason is in the message, try again later |
| `Could not fetch device code: <error>` | Usually a wrong serial, or a wrong or expired 2FA code. Run it again, EZVIZ sends a new code |
| `No devAuthCode in response` | EZVIZ answered without a code. Try again later |
| `Can't write <file> (<reason>), the code was NOT saved` | Something changed the file since the start. Run it again |

### ⚙️ Configuration

| Message | What to do |
|---|---|
| `BACKCHANNEL_CODEC must be PCMU or PCMA` | Fix `BACKCHANNEL_CODEC` in `docker-compose.yml` |
| `MOUNTS entry <entry>: stream must be main or sub` | Each entry in `MOUNTS` is `name=main` or `name=sub` |
| `Stream must be main or sub` | Only when starting `pull_es.py` by hand: its argument is `main` or `sub` |

### 🧰 helper quality

| Message | What to do |
|---|---|
| `<stream> resolution must be one of [...]` | Use one of the listed values. The sub stream is 720p only |
| `Fps must be one of [...] (0 = full)` | Use one of the listed values |
| `<stream> bitrate must be one of [...]` | Use one of the listed values |
| `Iframe interval must be 1..400` | Use a number in that range |
| `Can't save the backup to <file> (<reason>), nothing was written` | `/data` (or `BACKUP_DIR`) isn't writable, so the change wasn't made |
| `Write failed: <error>` | The doorbell refused the change or didn't keep it. The settings printed after it are what the doorbell has now. Restore the backup if needed |
| `Can't read <file>` | The backup file given to `restore` doesn't exist. Check with `ls /data` |
| `Backup is not a compression config saved by this tool` | That file isn't a `quality` backup |
| `Unexpected compression config size <n>` | The doorbell's settings aren't in the expected format (different model or firmware). Don't use `quality` on it |
| `<stream> block @<offset> doesn't look like a stream block` | Same as above |

### 🔁 helper reboot

| Message | What to do |
|---|---|
| `Reboot refused by the device (status <n>)` | The doorbell said no, the status is its own error number. Try again after a minute |

### 📦 After updating a library

| Message | What to do |
|---|---|
| `pylocalapi.local_stream lacks expected symbols [...]` | The new `pylocalapi` commit changed functions `pull.py` relies on. Go back to the previous `PYLOCAL_SHA` |
| `pylocalapi's live view plan has no media step, can't select sub` | Same as above |

---

## 📋 Notes and Limits <a name = "notes"></a>

- **H.264 only** — keep both doorbell streams on H.264 (it's the factory setting). `helper quality` won't switch them to H.265.
- **Harmless log line** — for viewers that don't ask for talk-back, GStreamer logs `rtsponvifmedia ... onvif-backchannel bin not found`. Nothing is wrong.
- **Night frame rate** — in low light the doorbell lowers its own frame rate on the main stream, around 10 fps at night instead of 15 by day. That's the camera, not the bridge.
- **Doorbell audio off** — a viewer can only connect once both video and audio arrive. If the doorbell sends no audio, the log says `video but no audio for 20s` and new viewers can't connect: set `NO_AUDIO=1`.
- **Lip sync** — within normal network jitter. The 4K full frames take a while to arrive, but that doesn't shift the timestamps.

---

## 🤖 AI Disclosure <a name = "ai"></a>

AI tools were used to help write the video and audio parts of this project: turning the doorbell's packets into H.264 and AAC (`pull.py`), the timestamps (`pull_es.py`), the GStreamer pipelines (`bridge.py`) and the talk-back encoding (`talk_sink.py`). These parts were manually reviewed and tested on a real HP7.

---

## ☕ Support Me <a name = "supportme"></a>

I created and currently maintain this project because I genuinely enjoy doing so. No need to tip, but if you'd still like to show some appreciation, you can do it here. Thank you!

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/Y8Y01NUQV3)

---

## ⚠️ Disclaimer <a name = "disclaimer"></a>

**EZVIZ HP7 Bridge** is an independent, open-source project for using EZVIZ doorbells locally over their LAN protocol. This project is **not affiliated with, endorsed by, sponsored by, or associated with** EZVIZ, Hikvision, or any of their subsidiaries, affiliates, or partners.

### Important Legal Notice

- 🔒 This project is **not an official product** of EZVIZ
- ⚖️ Use of this project does **not imply any compatibility, support, or approval** from EZVIZ
- 🏷️ All trademarks, service marks, and company names mentioned herein are the **property of their respective owners**
- ⚠️ **Use of this project is at your own risk** — I'm not responsible for any damages, malfunctions, warranty voids, or issues arising from its use
- 🛡️ This software is provided **"AS IS"** without warranty of any kind, express or implied
- 🔍 No proprietary code, trade secrets, or copyrighted materials from EZVIZ have been used in the development of this project

**By using this project, you acknowledge that you understand and accept these terms and any associated risks.**
