from bdh_sdk import PluginSpec, Setting, SettingsPage, Tile
from bdh_sdk.plugins import BOOL, LIFECYCLE_ALWAYS, MULTI, NETWORK_LAN

spec = PluginSpec(
    id="frame",
    app="frame",
    urls="frame.urls",
    status="frame.homepage.status",
    tiles=(
        Tile("Frame TV", "frame_index", "frame/hub/icon.svg", section="lodge",
             subtitle="Your photos on the Frame TVs", order=40),
    ),
    settings=(
        # How often the TVs change photo is set in the app itself (anyone using it can).
        Setting("shuffle", "Shuffle", type=BOOL, default=True),
        Setting("guest_uploads", "Guests can add photos during their stay", type=BOOL, default=True,
                help="Family photos come off the TVs during guest stays either way."),
        Setting("skip_tvs", "Leave these TVs alone", type=MULTI, default=None,
                choices_from="frame.discovery.tv_choices",
                help="Frame uses every Frame TV it finds on the network (it looks every 10 minutes; "
                     "the TV must be on). Pair new TVs on the TVs page above. Tick a TV to take "
                     "Frame's photos off it and leave it alone."),
        Setting("scan_subnets", "Also look for TVs on", default="",
                help="Other subnets with Frame TVs, e.g. 192.168.11.0/24 (the hub's own network "
                     "is always searched)."),
    ),
    settings_pages=(
        SettingsPage("TVs", "frame_tvs", subtitle="Pair Frame TVs and see how they are doing",
                     icon="fas fa-tv"),
    ),
    api_version=2,
    # Who is staying decides whether family or guest photos are on the TVs; the
    # TVs' outlets (optional, set on the TVs page) are Home Assistant switches.
    permissions=("stays.read", "ha.read:switch.*", "ha.call:switch.turn_on", "ha.call:switch.turn_off"),
    # Away: photos off the TVs, TVs and their outlets off. Home: back as they were.
    occupancy="frame.occupancy.request",
    occupancy_status="frame.occupancy.status",
    occupancy_label="TV photos",
    # The TVs are on the LAN (one is on another VLAN, reached through a UDM SNAT rule).
    network=NETWORK_LAN,
    # Keeps the TVs in step with the photos and ends guest stays at midnight.
    lifecycle=LIFECYCLE_ALWAYS,
    # Pillow holds a decoded photo while resizing an upload: a 24 MP iPhone HEIC
    # (no reduced-size decode like JPEG has) is ~72 MB.
    memory_mb=256,
)
