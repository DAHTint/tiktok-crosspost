# tiktok-crosspost

Copies every new @dahtint TikTok post to Instagram Reels, the Facebook Page and
YouTube Shorts, with the same video, cover and caption. Runs on GitHub Actions.
Separate from the DAHTint product: no customer data, no DAHTint code.

## What it does

1. Every 10 minutes it looks at the TikTok account.
2. A post it has not handled, and that is at least 15 minutes old, gets pulled:
   video (no watermark, best size available), cover, caption.
3. It checks the video has picture and sound, the cover is a real 9:16 image,
   and the caption is not empty.
4. It publishes to Instagram, Facebook and YouTube.
5. It sends one email alert: quiet when everything is up, loud when something
   failed (and one emergency mail an hour later if the loud one got no reply).

`state.json` is the list of posts already handled. A post is written there
before anything is published, so a post can never go out twice.

## Secrets (Settings -> Secrets and variables -> Actions)

| Name | What it is |
| --- | --- |
| `GMAIL_USER` | Gmail address the alerts are sent from |
| `GMAIL_APP_PASSWORD` | Gmail app password for that address |
| `ALERT_QUIET`, `ALERT_LOUD`, `ALERT_EMERGENCY` | the three alert addresses |
| `YT_CLIENT_ID`, `YT_CLIENT_SECRET`, `YT_REFRESH_TOKEN` | YouTube sign-in |
| `META_PAGE_TOKEN` | Facebook Page token (also used for Instagram) |

## Running it by hand

Actions -> crosspost -> Run workflow. With "Dry run" ticked it pulls the newest
post, prints what it found, and publishes nothing.
