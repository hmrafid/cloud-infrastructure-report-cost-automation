# AWS daily cost report

A Python program that reads one AWS account's costs and sends the report to the destinations switched on in a config file. Destinations can be Google Chat or email. You run the program yourself. It is not scheduled yet.

The report includes:

- the latest complete day's total
- the change from the day before
- month-to-date spend compared with the same point last month
- the top services for that day
- a forecast for the end of the month
- open cost anomalies

## What works now

The program reads a config file and prints which destinations are on or off, and which DigitalOcean teams are on or off. It does not call DigitalOcean yet. It then asks AWS Cost Explorer for the latest complete day, the day before that, and the change between them. It also adds up this month through that day and compares it with the same days of last month, and it lists the top five services for that day. It then asks Cost Explorer for a forecast of the rest of the month and adds that to the spend already recorded, which gives a month-end forecast and an 80% range. Those figures are Unblended Cost, with credits and refunds left out. Today's charges are skipped because they are still incomplete. If AWS has not marked any recent day complete, the program uses the latest earlier day and says that it is still estimated. It also lists open cost anomalies from the start of last month: anomalies whose end date is on or after the latest report day, and that were not marked as "not an anomaly". The finished report is printed and then sent to each destination that is switched on. Google Chat uses an incoming webhook. Email uses SMTP on port 587 with TLS.

Each run calls Cost Explorer for the daily totals, that day's costs grouped by service, the forecast, and the anomalies. The cost and forecast calls cost $0.01 each.

The program uses the AWS credentials already on this machine (`aws configure`, or access keys in the environment). The identity needs permission for `ce:GetCostAndUsage`, `ce:GetCostForecast`, and `ce:GetAnomalies`. Cost Explorer is called in `us-east-1`. If the forecast or anomaly permission is missing, the rest of the report still prints and that section says the permission is missing.

Requires Python 3.11.

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt
export GOOGLE_CHAT_WEBHOOK_URL='https://chat.googleapis.com/...'
.venv/bin/python cost_report.py --config config.example.json
```

`config.example.json` has the Google Chat destination `billing` switched on, so that command needs `GOOGLE_CHAT_WEBHOOK_URL`. The email destination `finance` is switched off.

To print the report without sending it:

```bash
.venv/bin/python cost_report.py --config config.example.json --dry-run
```

## Config

`config.example.json` lists destinations. Copy it to `config.json` to make a local file. `config.json` is gitignored.

A Google Chat destination needs `webhook_url`. An email destination needs `to`, `from`, `smtp_host`, and, when `smtp_user` is set, `smtp_password`. `${NAME}` reads that environment variable, so secrets stay out of git.

```json
{
  "destinations": [
    {
      "type": "google_chat",
      "name": "billing",
      "enabled": true,
      "webhook_url": "${GOOGLE_CHAT_WEBHOOK_URL}"
    },
    {
      "type": "email",
      "name": "finance",
      "enabled": false,
      "to": "finance@example.com",
      "from": "reports@example.com",
      "smtp_host": "smtp.example.com",
      "smtp_port": 587,
      "smtp_user": "${SMTP_USER}",
      "smtp_password": "${SMTP_PASSWORD}"
    }
  ]
}
```

| Field | Meaning |
| --- | --- |
| `type` | Where the report goes. `google_chat` or `email`. |
| `name` | A label so two destinations of the same type can be told apart. |
| `enabled` | `true` sends the report there. `false` keeps it in the list but skips it. |
| `webhook_url` | Google Chat only. The incoming webhook. |
| `to`, `from`, `smtp_host`, `smtp_port` | Email only. Who receives the report, who it is from, and the SMTP server. Port `587` is the default. |
| `smtp_user`, `smtp_password` | Email only. The SMTP login. |

To send email, set `finance` to `"enabled": true`, replace the example addresses and SMTP host, and set `SMTP_USER` and `SMTP_PASSWORD`.

`digitalocean_teams` lists the three teams. Each team has a `name`, an `enabled` switch, and a `token`. `${DO_TOKEN_TEAM_ONE}` and the other token variables read the team API tokens from the environment. Replace `team-one`, `team-two`, and `team-three` with the real team names.

At least one destination must be enabled. A missing file, invalid JSON, an unknown `type`, or an enabled destination that is missing its webhook or SMTP settings stops the program with an error.
