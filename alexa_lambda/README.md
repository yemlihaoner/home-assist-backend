# Connecting Your Physical Amazon Echo (Alexa Smart Home Skill v3)

`alexa_lambda/handler.py` uses **only the Python standard library**, so you can paste or zip it directly into AWS Lambda with zero external layers.

## Supported Alexa Smart Home v3 Interfaces
- `Alexa.Authorization` (`AcceptGrant`)
- `Alexa.Discovery` (auto-discovers real devices + Scenes; automatically hides duplicate mock lights/TVs once real hardware is paired)
- `Alexa.PowerController` (`TurnOn`, `TurnOff`)
- `Alexa.BrightnessController` (`SetBrightness`, `AdjustBrightness`)
- `Alexa.ColorTemperatureController` (`SetColorTemperature`, `IncreaseColorTemperature`, `DecreaseColorTemperature`)
- `Alexa.ColorController` (`SetColor` — HSB ↔ CIE 1931 XY)
- `Alexa.Speaker` (`SetVolume`, `AdjustVolume`, `SetMute`)
- `Alexa.InputController` (`SelectInput` — HDMI 1, HDMI 2, Home)
- `Alexa.Launcher` (`LaunchTarget` — Netflix, YouTube, Prime Video, Disney+, Apple TV, Spotify)
- `Alexa.SceneController` (`Activate` — triggers any saved Home Assist Scene)
- `Alexa.EndpointHealth` (reports `OK` / `UNREACHABLE`)

> **Hybrid Phone WebSocket Relay:** When the Hub runs inside Docker on macOS (without direct BLE/LAN access), keeping the Home Assist mobile app open maintains a bidirectional WebSocket relay on `/ws/v1/events`. Your phone registers paired Hue BLE bulbs and Samsung TVs with the Hub so Alexa can discover and control them seamlessly.

## Setup Steps (Free Tier, Personal Dev Mode — No Certification Required)

1. **Expose your self-hosted Hub over HTTPS**
   - Use the `cloudflared` profile in `docker-compose.yml` (`CLOUDFLARE_TUNNEL_TOKEN=...`) to get a public `https://hub.yourdomain.com` URL without opening router ports.
2. **Deploy `alexa_lambda/handler.py` to AWS Lambda**
   - Create a Python 3.11+ Lambda function in `us-east-1` (North America) or `eu-west-1` (Europe).
   - Set environment variable: `HOME_ASSIST_BASE_URL=https://hub.yourdomain.com`.
   - Set Lambda timeout to **10 seconds** (default 3s is too short for cold BLE/WoL wake).
   - Add an **Alexa Smart Home** trigger and copy the Lambda ARN.
3. **Create a Smart Home Skill in Amazon Developer Console**
   - Create a new **Smart Home** skill (v3) and paste your Lambda ARN under **Default Endpoint**.
   - Under **Account Linking** (you can copy these values directly from the mobile app's **Alexa Smart Home** sheet):
     - Authorization URI: `https://hub.yourdomain.com/api/v1/oauth/authorize`
     - Access Token URI: `https://hub.yourdomain.com/api/v1/oauth/token`
     - Client ID & Secret: match `HOME_ASSIST_ALEXA_CLIENT_ID` and `HOME_ASSIST_ALEXA_CLIENT_SECRET` in your `.env`.
     - Authentication Scheme: **HTTP Basic** (or credentials in request body — both are supported).
4. **Enable in Alexa App**
   - Open the Alexa app on your phone → **Skills & Games → Your Skills → Dev** → enable and sign in with your Home Assist account → say *"Alexa, discover devices"*.
