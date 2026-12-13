# Agent Runtime

This repository contains reusable capabilities. The user and CEO agents use them.

## Capabilities

| ID | Use it to | Guide |
|---|---|---|
| `content.extract_url` | Get the content of a URL: video transcripts (YouTube, Bilibili, WeChat Channels), WeChat articles, and web page text. | `capabilities/content.extract_url/AGENT_GUIDE.md` |
| `video.generate_subtitles` | Make SRT and VTT subtitles for a local video file. Put the subtitles into an MP4. | `capabilities/video.generate_subtitles/AGENT_GUIDE.md` |
| `document.pptx_to_md` | Convert a PPTX file to Markdown, with OCR of images. | `capabilities/document.pptx_to_md/AGENT_GUIDE.md` |
| `document.pdf_to_txt` | Convert a PDF file to plain text. Uses the text layer. Uses local OCR for scanned pages. | `capabilities/document.pdf_to_txt/AGENT_GUIDE.md` |
| `discord.channel` | Read messages in a Discord channel. Send a reply. Add a reaction. Delete a message. | `capabilities/discord.channel/AGENT_GUIDE.md` |
|`video.download`|Download the video file (MP4) of a URL. Up to 1080p by default. Audio is not converted.|`capabilities/video.download/AGENT_GUIDE.md`|
|`audio.download`|Download the audio of a URL as an MP3 file.|`capabilities/audio.download/AGENT_GUIDE.md`|
|`k3s.deploy_image`|Build a local image and deploy it to a k3s node: import into containerd, restart the Deployment, check health, remove old tags.|`capabilities/k3s.deploy_image/AGENT_GUIDE.md`|
|`browser.run_flow`|Run a YAML list of browser steps in a real Chrome profile: sign on, click, fill, download, extract. Site recipes are in `flows/<site>/`.|`capabilities/browser.run_flow/AGENT_GUIDE.md`|
|`wechat.login`|Start or check the WeChat Official Accounts backend session in a controlled Chrome profile.|`capabilities/wechat.login/AGENT_GUIDE.md`|
|`wechat.article`|Extract a WeChat article. Create a draft from HTML or Markdown and images. Reprint an original article.|`capabilities/wechat.article/AGENT_GUIDE.md`|
|`wechat.draft`|List drafts. Set a cover. Publish a draft with 群发通知 off. Delete a draft.|`capabilities/wechat.draft/AGENT_GUIDE.md`|
|`music.playlist_to_cloud`|Download Spotify playlists with Downtify. Upload the tracks to OneDrive with rclone.|`capabilities/music.playlist_to_cloud/AGENT_GUIDE.md`|
|`music.fill_from_youtube`|Find playlist tracks that Downtify missed. Match the audio on YouTube. Add them to the cloud folder.|`capabilities/music.fill_from_youtube/AGENT_GUIDE.md`|
|`music.verify_playlist`|Check every track of a playlist against the Spotify preview. Find covers and wrong edits.|`capabilities/music.verify_playlist/AGENT_GUIDE.md`|
| `verify.web_ui` | Open a page in headless Chrome over CDP: capture desktop and mobile screenshots, check DOM selectors and text, collect console errors. | `capabilities/verify.web_ui/AGENT_GUIDE.md` |

## Rules

1. Before you start, run `git pull`.
2. Read the table above. If a capability does the task, use it. Do not write new code for the same task.
3. Read the guide of a capability before you run it.
4. If you write code that you can use again, make it a capability:
   1. Make the folder `capabilities/<domain>.<action>/`.
   2. Put an executable `run` and an `AGENT_GUIDE.md` in the folder. Add `setup` if the capability needs dependencies.
   3. Add one row to the table above.
   4. Test the capability.
   5. Commit and push.
5. If you change a capability, run its tests. Then commit and push.
6. Put temporary files in `.runtime/temp/<task-name>/` at the repository root. When the task is complete, delete your folder. Do not delete other folders in `.runtime/temp/`. Browser profiles live in `.runtime/browser.run_flow/profiles/`. Set `AGENT_RUNTIME_DIR` to change the runtime root. Do not commit `.runtime/`.
7. Keep secrets in Infisical, the canonical secret store. Run a capability with `infisical run -- <command>`. Or configure a gitignored `.infisical.json` at the repository root. `.env` at the repository root is an optional local fallback and cache. Do not commit `.env` or `.infisical.json`.
8. Write guides in ASD-STE100 style: short sentences, one instruction in each sentence, imperative verbs.
9. Put browser recipes in `flows/<site>/<task>.yaml`. Reference credentials as `${secret:KEY}` from Infisical. Do not put credential values in a flow.
