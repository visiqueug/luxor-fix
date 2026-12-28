"""Version and links shown in the GUI. The version is defined only here."""
from urllib.parse import urlsplit
import webbrowser

APP_VERSION = '0.3.1'
STEAM_GUIDE_URL = 'https://steamcommunity.com/sharedfiles/filedetails/?id=3826929937'


def is_steam_community_url(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    # Comparing netloc also rules out ports, credentials and subdomains.
    return parts.scheme == 'https' and parts.netloc == 'steamcommunity.com'


def open_steam_guide(url=STEAM_GUIDE_URL):
    """Open the guide in the default browser. Rating it is left to the user."""
    if not is_steam_community_url(url):
        raise ValueError('Nur HTTPS-Links zu steamcommunity.com sind erlaubt.')
    return webbrowser.open(url)
