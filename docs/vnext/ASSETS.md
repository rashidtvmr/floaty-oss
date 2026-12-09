# Reference assets
Original 31 PNG screenshots and 2 standalone HTML prototypes recovered from chat. Archive filename: floaty-vnext-design-assets.zip. SHA256: 27dfdbe653489f6573ee84106926bf856a3b9ccabc5ae9f5fb2bf4e1f6e59468. Archive contains docs/vnext/assets/ and SHA256SUMS. Binary assets are supplied separately; not yet committed because local container cannot access GitHub network and connector cannot transfer local file bytes directly. Do not mark FXN-050 ready until extracted and committed:
```sh
git switch spec/floaty-vnext-provider-platform
unzip /path/to/floaty-vnext-design-assets.zip -d .
(cd docs/vnext/assets && sha256sum -c SHA256SUMS)
git add docs/vnext/assets
git commit -m "docs: attach original Floaty design references"
git push origin spec/floaty-vnext-provider-platform
```
Use v2 as overlay authority; earlier screenshots as settings/onboarding reference. Files:
01-desktop.png, 02-idle.png, 03-streaming.png, 04-pinned.png, 05-windows.png, 06-linux.png, 07-session.png, 08-history.png, 09-capture.png, 10-audio.png, 11-providers.png, 12-appearance.png, 13-shortcuts.png, 14-privacy.png, 15-diagnostics.png, 16-onboarding.png, 17-permissions.png, 18-onboarding-provider.png, 19-onboarding-personalize.png, 20-capture-consent.png, 21-mobile.png, 22-mobile-settings.png, 23-mobile-appearance.png, v2-appearance.png, v2-interactive.png, v2-linux.png, v2-mobile.png, v2-moved.png, v2-pass-through.png, v2-shortcuts.png, v2-windows.png, floaty-preview.html, floaty-v2.html.
New race/model/telemetry views must be designed by implementation agent using tokens; original images don't depict them. HTML is a visual/interaction reference, not a native implementation.
