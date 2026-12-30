"""Read technical defaults from legacy saved projects. No suggestions for new edits."""

FORMATS = {
    "engineering": ("blueprint","none",.16,"plain",True),
    "essay": ("press","calm",.18,"plain",False),
    "benchmark": ("quasar","none",.15,"plain",False),
    "launch": ("carbon","upbeat",.28,"pulse",True),
    "tutorial": ("terminal","none",.1,"plain",False),
    "interview": ("mono","none",.1,"plain",False),
    "research": ("lab","none",.13,"plain",False),
    "news": ("polar","none",.18,"plain",True),
    "design": ("studio","warm",.19,"plain",False),
    "podcast": ("marine","none",.1,"plain",False),
    "history": ("ember","warm",.16,"plain",False),
    "concept": ("ink","calm",.19,"plain",False),
}


def defaults(tl):
    if not tl.get("recipe"):
        return tl
    key = tl["recipe"]
    if key not in FORMATS:
        from .videomake import VideoError
        raise VideoError("recipe: " + ", ".join(FORMATS))
    style, music, volume, sub, fx = FORMATS[key]
    return dict({"style":style,"music":music,"music_volume":volume,"subtitle_style":sub,
                 "sound_design":fx,"transition":"cut"}, **tl)
