# Connecting Your Physical Amazon Echo (Alexa Smart Home Skill v3)

`alexa_lambda/handler.py` uses **only the Python standard library**, so you can paste or zip it directly into AWS Lambda with zero external layers.

## Setup Steps (Free Tier, Personal Dev Mode — No Certification Required)

1. **Expose your self-hosted Hub over HTTPS**
   - Use the `cloudflared` profile in `docker-compose.yml` (`CLOUDFLARE_TUNNEL_TOKEN=...`) to get a public `https://hub.yourdomain.com` URL without opening router ports.
2. **Deploy `alexa_lambda/handler.py` to AWS Lambda**
   - Create a Python 3.11+ Lambda function in `us-east-1` (North America) or `eu-west-1` (Europe).
   - Set environment variable: `HOME_ASSIST_BASE_URL=https://hub.yourdomain.com`.
   - Add an **Alexa Smart Home** trigger and copy the Lambda ARN.
3. **Create a Smart Home Skill in Amazon Developer Console**
   - Create a new **Smart Home** skill (v3) and paste your Lambda ARN under **Default Endpoint**.
   - Under **Account Linking**:
     - Authorization URI: `https://hub.yourdomain.com/api/v1/oauth/authorize`
     - Access Token URI: `https://hub.yourdomain.com/api/v1/oauth/token`
     - Client ID & Secret: match `HOME_ASSIST_ALEXA_CLIENT_ID` and `HOME_ASSIST_ALEXA_CLIENT_SECRET` in your `.env`.
4. **Enable in Alexa App**
   - Open the Alexa app on your Samsung phone → **Skills & Games → Your Skills → Dev** → enable and link your account → say *"Alexa, discover devices"*.
