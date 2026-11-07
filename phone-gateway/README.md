# Phone gateway

This directory contains the web phone/SMS client, Asterisk/SIP integration, deployment helpers, and platform checks.

## Main entry points

- `rp/` — phone and SMS web application.
- `sms_dashboard.py`, `gateway_sms.py`, `asterisk_sms_ingest.py` — SMS persistence and transport.
- `voice/` — incoming-call routing, push notifications, SIP/RTP checks, and deployment helpers.
- `ios/` — Swift Package and native call/audio sources.

Runtime credentials, VAPID keys, cookies, databases, server state, device logs, APK/JAR outputs, and private handoff records are intentionally excluded. Configure the target host with local secrets before deployment.
