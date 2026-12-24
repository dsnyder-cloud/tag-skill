"""Names excluded when walking extra-media folders, not the movie/TV libraries."""

# NAS housekeeping directories are reserved names, not every @ prefix.
# In extra-media libraries, @creator is commonly an ordinary folder name.
NAS_SYSTEM_NAMES = frozenset({
    "@eadir", "@recycle", "@snapshot", "@recently-snapshot", "@transcode",
    "@tmp", "@temp", "@synologydrive", "@appdata", "@appstore",
    "@database", "@docker", "@sharesnap", "@synoeastream",
})


def skip_extra_media(name):
    return name.startswith((".", "#")) or name.casefold() in NAS_SYSTEM_NAMES
