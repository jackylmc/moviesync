# MovieSync
MovieSync watches your screen and drives two smart lights from the movie you are playing.
- **WiFi 5001** is the overhead Tuya bulb. It samples the full active picture and makes a slower room wash.
- **CozyLife RGB stand bulb** sits to the left of the monitor. It samples the left side of the screen and reacts faster as a directional accent.
Press `Ctrl+C` to stop. Both lights are restored to the state they had at startup.
## Requirements
- Windows with Python 3
- The two bulbs on the same local network as this PC
- Python packages:
```powershell
py -m pip install mss numpy tinytuya
```
Close the Tuya Smart / Smart Life app on your phone before starting. Those apps can hold the overhead bulb connection.
## Setup
1. Copy the example config and fill in your own device details:
```powershell
copy config.example.json config.local.json
```
2. Edit `config.local.json`:
```json
{
  "lan_prefix": "192.168.1",
  "tuya": {
    "name": "WiFi 5001",
    "id": "YOUR_DEVICE_ID",
    "key": "YOUR_LOCAL_KEY",
    "ip": "192.168.1.X",
    "version": "3.5"
  },
  "cozylife": {
    "ip": "192.168.1.X",
    "port": 5555,
    "mac": "YOUR_MAC_ADDRESS"
  }
}
```
`config.local.json` stays on your computer. It is ignored by Git and should never be committed.
`devices.example.json` is only a placeholder reference for the Tuya bulb. MovieSync reads `config.local.json`.
## Run
```powershell
py movie_sync.py
```
Optional flags:
```powershell
py movie_sync.py --debug
py movie_sync.py --test
```
- `--debug` prints live sampling and colour values.
- `--test` runs a short overhead-light colour, fire, and lightning demo, then restores the bulb.
To check the CozyLife bulb by itself:
```powershell
py test_cozylife.py
```
That test cycles red, green, and yellow.
## How it works
1. MovieSync captures the primary monitor about 20 times a second.
2. It ignores the top and bottom 12% of the frame so widescreen letterbox bars do not wash out the colours.
3. The overhead bulb uses the full active width. Colour changes are smoothed, and brightness is capped so white flashes are less harsh.
4. The left bulb uses the left part of the picture, with faster blending and a stronger saturation boost.
5. Near-black pixels are down-weighted so dark scenes stay dim instead of turning muddy grey or brown.
6. The overhead bulb can also flash for detected lightning and flicker for large fire or explosion scenes.
7. CozyLife updates run on a separate thread, so a slow bulb packet does not freeze the overhead light.
## If a bulb IP changes
MovieSync tries the saved IP first.
- If WiFi 5001 does not answer, TinyTuya scans for the saved device ID and writes the new IP back to `config.local.json`.
- If the CozyLife bulb does not answer, MovieSync scans `lan_prefix`.1-254 on port 5555, matches the saved MAC address, and saves the new IP.
## Tuning
The sampling zones, smoothing, saturation, and brightness caps are constants at the top of `movie_sync.py`. Change those values if you want a slower wash, a brighter overhead cap, or a wider left-side sample.
## Privacy
Do not commit:
- `config.local.json`
- `devices.json`
- `tinytuya.json`
- `snapshot.json`
- `.env` files
Those files can contain local keys, device IDs, IP addresses, and cloud API secrets.
