"""Publishing to YouTube, Instagram, TikTok and X through their official APIs.

One adapter per platform (``youtube``, ``instagram``, ``tiktok``, ``x``)
behind a common interface (``base.Adapter``), one persistent job queue
(``queue.PublishQueue``) and one encrypted credential vault
(``credentials.Vault``, Windows DPAPI like the existing YouTube sign-in).
See docs/PUBLISHING.md.
"""
