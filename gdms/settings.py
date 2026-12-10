import os
import re
import shlex
import shutil
import logging
import functools
import sys
from math import trunc
from configparser import ConfigParser, ParsingError
from gettext import gettext as _, pgettext as C_

from gi.repository import Gio, GLib

from gdms import APP_ID
from gdms import env
from gdms import gresource
from gdms import background
from gdms.cmd import Command, CommandList
from gdms.enums import PackageType, BackgroundType
from gdms.utils import GSettings
from gdms.themes import shell_themes

logger = logging.getLogger(__name__)


main_settings          = GSettings.new_delayed(APP_ID)
accessibility_settings = GSettings.new_delayed(APP_ID + '.accessibility')
appearance_settings    = GSettings.new_delayed(APP_ID + '.appearance')
font_settings          = GSettings.new_delayed(APP_ID + '.fonts')
login_screen_settings  = GSettings.new_delayed(APP_ID + '.misc')
night_light_settings   = GSettings.new_delayed(APP_ID + '.night-light')
mouse_settings         = GSettings.new_delayed(APP_ID + '.mouse')
pointing_settings      = GSettings.new_delayed(APP_ID + '.pointing')
power_settings         = GSettings.new_delayed(APP_ID + '.power')
touchpad_settings      = GSettings.new_delayed(APP_ID + '.touchpad')
sound_settings         = GSettings.new_delayed(APP_ID + '.sound')
top_bar_settings       = GSettings.new_delayed(APP_ID + '.top-bar')


all_settings = (
    main_settings,
    accessibility_settings,
    appearance_settings,
    font_settings,
    login_screen_settings,
    night_light_settings,
    mouse_settings,
    pointing_settings,
    power_settings,
    touchpad_settings,
    sound_settings,
    top_bar_settings,
)


class LogoImageNotFoundError (FileNotFoundError): pass


def _GSettings(schema_id):
    if Gio.SettingsSchemaSource.get_default().lookup(schema_id, recursive=True):
        return GSettings(schema_id)


_commands = CommandList()


def _get_gnome_major_version() -> int | None:
    '''Return the host GNOME Shell major version, if available.'''

    command = Command('gnome-shell', '--version')

    try:
        proc = command.run(capture_output=True, text=True)
    except FileNotFoundError:
        return None

    if proc.returncode != 0:
        return None

    if match := re.search(r'\b(\d+)\b', proc.stdout):
        return int(match.group(1))


def _is_gnome_49_or_newer() -> bool:
    gnome_major_version = _get_gnome_major_version()
    return gnome_major_version is not None and gnome_major_version >= 49


UBUNTU_LOGIN_SCREEN_SCHEMA = 'com.ubuntu.login-screen'
UBUNTU_BACKGROUND_DIR = '/usr/local/share/backgrounds/gdm-settings'

GDM_CONF_DIR = '/etc/dconf/db/gdm.d'
GDM_CONF_FILE = os.path.join(GDM_CONF_DIR, '95-gdm-settings')
GDM_PROFILE_FILE = '/etc/dconf/profile/gdm'
GDM_VENDOR_PROFILE_FILE = '/usr/share/dconf/profile/gdm'


@functools.cache
def has_ubuntu_login_screen_background() -> bool:
    '''
    Whether the host GNOME Shell reads the login screen background from
    Ubuntu's 'com.ubuntu.login-screen' GSettings schema.

    When it does, the background is set through dconf and the shell theme
    GResource file does not need to be modified.
    '''

    command = Command('gsettings', 'list-keys', UBUNTU_LOGIN_SCREEN_SCHEMA)

    try:
        proc = command.run(capture_output=True, text=True)
    except FileNotFoundError:
        return False

    return proc.returncode == 0 and 'background-picture-uri' in proc.stdout.split()


def _safe_color(settings: GSettings, key: str) -> str:
    '''
    Get a color setting normalized to 'rgb(r,g,b)'.

    The value is written into dconf keyfiles and CSS as root, so anything that
    isn't a valid color must not pass through: it could inject other keys.
    The alpha channel is dropped too: GNOME Shell on Ubuntu ignores a
    'background-color' value that contains 'rgba'.
    '''

    value = settings[key]
    try:
        red, green, blue = background.parse_color(value)
    except ValueError:
        logger.warning("Ignoring invalid color %r for '%s'", value, key)
        settings.reset(key)
        red, green, blue = background.parse_color(settings[key])
    return f'rgb({red},{green},{blue})'


def _safe_image_extension(path: str) -> str:
    '''
    Get the file name extension of an image, if it only has safe characters
    (it ends up in a file name, a URI in a dconf keyfile and CSS).
    '''

    extension = os.path.splitext(path)[1].lower()
    return extension if re.fullmatch(r'\.[a-z0-9]{1,8}', extension) else ''


def _prepare_background_image() -> str | None:
    '''
    Get the path of the image to show as the login screen background, after
    applying blur and brightness, or generating a gradient. None if the
    background is not an image.
    '''

    background_type = BackgroundType[appearance_settings['background-type']]

    if background_type is BackgroundType.image:
        image = appearance_settings['background-image']
        if not image:
            return None
        if not os.path.isfile(image):
            raise gresource.BackgroundImageNotFoundError(2, 'No such file', image)

        blur = appearance_settings['background-blur']
        brightness = appearance_settings['background-brightness']
        if not background.needs_processing(blur, brightness):
            return image

        processed = os.path.join(env.TEMP_DIR, 'background-processed.jpg')
        background.process_image(image, blur, brightness, processed)
        return processed

    if background_type is BackgroundType.gradient:
        gradient = os.path.join(env.TEMP_DIR, 'background-gradient.png')
        background.make_gradient(_safe_color(appearance_settings, 'background-color'),
                                 _safe_color(appearance_settings, 'background-color-2'),
                                 appearance_settings['gradient-direction'],
                                 gradient)
        return gradient

    return None


def _get_ubuntu_background_conf() -> str:
    '''
    Get the dconf keyfile section for the login screen background on Ubuntu,
    and queue the commands that install the background image (if any).
    '''

    background_type = BackgroundType[appearance_settings['background-type']]
    adjustment_strat = appearance_settings['bg-adjustment']

    picture_uri = ''
    color = ''
    size = 'default'
    repeat = 'default'

    # Remove the image installed by a previous run (if any)
    _commands.add(f"rm -rf {shlex.quote(UBUNTU_BACKGROUND_DIR)}")

    if image := _prepare_background_image():
        # The greeter runs as a system user that can't read the user's home
        # directory, so the image is copied to a system directory.
        extension = _safe_image_extension(image)
        installed_image = os.path.join(UBUNTU_BACKGROUND_DIR, 'background' + extension)
        temp_image = os.path.join(env.TEMP_DIR, 'background.temp')
        shutil.copy(image, temp_image)
        _commands.add(f"install -Dm644 {shlex.quote(temp_image)} -T {shlex.quote(installed_image)}")

        picture_uri = GLib.filename_to_uri(installed_image, None)

        if background_type is BackgroundType.gradient or adjustment_strat == 'zoom':
            size, repeat = 'cover', 'no-repeat'
        elif adjustment_strat == 'fit':
            size, repeat = 'contain', 'no-repeat'
        elif adjustment_strat == 'center':
            size, repeat = 'auto', 'no-repeat'
        else: # adjustment_strat == 'repeat'
            size, repeat = 'auto', 'repeat'

    elif background_type is BackgroundType.color:
        color = _safe_color(appearance_settings, 'background-color')

    conf  =  "#----------- Background (Ubuntu) ------------\n"
    conf += f"[{UBUNTU_LOGIN_SCREEN_SCHEMA.replace('.', '/')}]\n"
    conf +=  "#--------------------------------------------\n"
    conf += f"background-picture-uri='{picture_uri}'\n"
    conf += f"background-color='{color}'\n"
    conf += f"background-size='{size}'\n"
    conf += f"background-repeat='{repeat}'\n"
    conf +=  "\n"

    return conf


def _get_gdm_profile_contents() -> str | None:
    '''
    Get the contents to write to the GDM dconf profile, or None if the profile
    already makes GDM read our settings and must be left alone.

    The profile is never written from scratch when one exists: other tools
    and the distribution configure it too. We only add
    the 'system-db:gdm' line that makes GDM read '/etc/dconf/db/gdm.d'.
    '''

    base = None
    profile_exists = False

    for path in GDM_PROFILE_FILE, GDM_VENDOR_PROFILE_FILE:
        if os.path.isfile(env.HOST_ROOT + path):
            with open(env.HOST_ROOT + path) as profile:
                base = profile.read()
            profile_exists = path == GDM_PROFILE_FILE
            break

    if base is None:
        # Neither an admin nor a vendor profile: use GDM's traditional one
        return ("user-db:user\n"
                "system-db:gdm\n"
                "file-db:/usr/share/gdm/greeter-dconf-defaults\n")

    lines = base.splitlines()

    if any(line.strip() == 'system-db:gdm' for line in lines):
        # A vendor profile that already has it needs no admin copy
        return None

    # Insert after the last 'user-db:' line, so that the order of databases
    # (user > system > file defaults) is kept
    insert_at = 0
    for index, line in enumerate(lines):
        if line.strip().startswith('user-db:'):
            insert_at = index + 1
    lines.insert(insert_at, 'system-db:gdm')

    return '\n'.join(lines) + '\n'


def init():
    '''Initialize the settings module'''
    os.makedirs(env.TEMP_DIR, exist_ok=True)
    if main_settings["never-applied"] and env.PACKAGE_TYPE is not PackageType.Flatpak:
        load_from_session()


def finalize():
    '''Finalize the settings module'''
    shutil.rmtree(path=env.TEMP_DIR, ignore_errors=True)


def load_from_session():
    '''Load user's Gnome settings into the app'''

    if user_settings := _GSettings('org.gnome.shell.extensions.user-theme'):
        appearance_settings['shell-theme'] = user_settings['name']

    if user_settings := _GSettings("org.gnome.desktop.a11y"):
        source_key = "always-show-universal-access-status"
        target_key = "always-show-accessibility-menu"
        accessibility_settings[target_key] = user_settings[source_key]

    if user_settings := _GSettings("org.gnome.desktop.interface"):
        appearance_settings['light-mode'] = user_settings["color-scheme"] == 'prefer-light'
        appearance_settings['accent-color'] = user_settings["accent-color"]
        appearance_settings['icon-theme'] = user_settings["icon-theme"]
        appearance_settings['cursor-theme'] = user_settings["cursor-theme"]

        font_settings['font'] = user_settings["font-name"]
        font_settings['antialiasing'] = user_settings["font-antialiasing"]
        font_settings['hinting'] = user_settings["font-hinting"]
        font_settings['scaling-factor'] = user_settings["text-scaling-factor"]

        pointing_settings['cursor-size'] = user_settings["cursor-size"]

        top_bar_settings['show-date'] = user_settings["clock-show-date"]
        top_bar_settings['show-weekday'] = user_settings["clock-show-weekday"]
        top_bar_settings['time-format'] = user_settings["clock-format"]
        top_bar_settings['show-seconds'] = user_settings["clock-show-seconds"]
        top_bar_settings['show-battery-percentage'] = user_settings["show-battery-percentage"]

    if user_settings := _GSettings("org.gnome.desktop.sound"):
        sound_settings['theme'] = user_settings["theme-name"]
        sound_settings['event-sounds'] = user_settings["event-sounds"]
        sound_settings['feedback-sounds'] = user_settings["input-feedback-sounds"]
        sound_settings['over-amplification'] = user_settings["allow-volume-above-100-percent"]

    if user_settings := _GSettings("org.gnome.desktop.peripherals.mouse"):
        mouse_settings['pointer-acceleration'] = user_settings["accel-profile"]
        mouse_settings['natural-scrolling'] = user_settings["natural-scroll"]
        mouse_settings['speed'] = user_settings["speed"]

    if user_settings := _GSettings("org.gnome.desktop.peripherals.touchpad"):
        touchpad_settings['tap-to-click'] = user_settings["tap-to-click"]
        touchpad_settings['natural-scrolling'] = user_settings["natural-scroll"]
        touchpad_settings['two-finger-scrolling'] = user_settings["two-finger-scrolling-enabled"]
        touchpad_settings['disable-while-typing'] = user_settings["disable-while-typing"]
        touchpad_settings['speed'] = user_settings["speed"]
        if user_settings["send-events"] == 'enabled':
            touchpad_settings['enable'] = True
            touchpad_settings['disable-on-external-mouse'] = False
        elif user_settings["send-events"] == 'disabled':
            touchpad_settings['enable'] = False
            touchpad_settings['disable-on-external-mouse'] = False
        elif user_settings["send-events"] == 'disabled-on-external-mouse':
            touchpad_settings['enable'] = True
            touchpad_settings['disable-on-external-mouse'] = True

    if user_settings := _GSettings("org.gnome.settings-daemon.plugins.power"):
        power_settings['power-button-action'] = user_settings['power-button-action']
        power_settings['auto-power-saver'] = user_settings['power-saver-profile-on-low-battery']
        power_settings['dim-screen'] = user_settings['idle-dim']
        power_settings['suspend-on-ac'] = user_settings['sleep-inactive-ac-type'] == 'suspend'
        power_settings['suspend-on-ac-delay'] = user_settings['sleep-inactive-ac-timeout'] / 60
        power_settings['suspend-on-battery'] = user_settings['sleep-inactive-battery-type'] == 'suspend'
        power_settings['suspend-on-battery-delay'] = user_settings['sleep-inactive-battery-timeout'] / 60

    if user_settings := _GSettings("org.gnome.desktop.session"):
        if user_settings['idle-delay']:
            power_settings['blank-screen'] = True
            power_settings['idle-delay'] = user_settings['idle-delay'] / 60
        else:
            power_settings['blank-screen'] = False

    if user_settings := _GSettings("org.gnome.settings-daemon.plugins.color"):
        night_light_settings['enabled'] = user_settings["night-light-enabled"]
        night_light_settings['schedule-automatic'] = user_settings["night-light-schedule-automatic"]
        night_light_settings['temperature'] = user_settings["night-light-temperature"]

        def hour_minute(decimal_time):
            hour = trunc(decimal_time)
            minute = round((decimal_time % 1) * 60)
            if minute == 60:
                hour += 1
                minute = 0
            return hour, minute

        start_time = user_settings["night-light-schedule-from"]
        start_hour, start_minute = hour_minute(start_time)
        night_light_settings['start-hour'] = start_hour
        night_light_settings['start-minute'] = start_minute

        end_time = user_settings["night-light-schedule-to"]
        end_hour, end_minute = hour_minute(end_time)
        night_light_settings['end-hour'] = end_hour
        night_light_settings['end-minute'] = end_minute

    if user_settings := _GSettings("org.gnome.login-screen"):
        login_screen_settings['enable-welcome-message'] = user_settings["banner-message-enable"]
        login_screen_settings['welcome-message'] = user_settings["banner-message-text"]
        login_screen_settings['logo'] = user_settings["logo"]
        login_screen_settings['enable-logo'] = bool(user_settings["logo"])
        login_screen_settings['disable-restart-buttons'] = user_settings["disable-restart-buttons"]
        login_screen_settings['disable-user-list'] = user_settings["disable-user-list"]
        login_screen_settings['enable-fingerprint-authentication'] = (
            user_settings["enable-fingerprint-authentication"]
        )


def load_from_file(filename=None):
    config_parser = ConfigParser()

    try:
        if filename:
            logger.info(_("Importing from file '{filename}'").format(filename=filename))
            config_parser.read(filename)
        else:
            logger.info(_('Importing from standard input'))
            config_parser.read_file(sys.stdin)
    except ParsingError:
        logger.error(_('Failed to parse import file'))
        raise
    except UnicodeDecodeError:
        logger.error(_('Failed to read import file. Not encoded in UTF-8'))
        raise

    for settings in all_settings:
        section_name = settings.props.schema_id
        if section_name not in config_parser:
            logger.warn(_("Imported file does not have section '{section_name}'"
                          ).format(section_name=section_name))
            continue
        for key in settings:
            if key not in config_parser[section_name]:
                logger.warn(_("Imported file does not have key '{key_name}' in section '{section_name}'"
                              ).format(key_name=key, section_name=section_name))
                continue
            key_type = type(settings[key])
            if key_type == bool:
                settings[key] = config_parser.getboolean(section_name, key)
            else:
                settings[key] = key_type(config_parser[section_name][key])


def save_to_file(filename=None):
    config_parser = ConfigParser()

    for settings in all_settings:
        section_name = settings.props.schema_id
        config_parser[section_name] = {}
        for key in settings:
            config_parser[section_name][key] = str(settings[key])

    if filename:
        logger.info(_("Exporting to file '{filename}'").format(filename=filename))
        try:
            with open(filename, 'w') as outfile:
                config_parser.write(outfile)
        except PermissionError:
            logger.error(_("Cannot write to file '{filename}'. Permission denied"
                           ).format(filename=filename))
            raise
        except IsADirectoryError:
            logger.error(_("Cannot write to file '{filename}'. A directory with "
                            "the same name already exists"
                           ).format(filename=filename))
            raise
    else:
        logger.info(_('Exporting to standard output'))
        config_parser.write(sys.stdout)


def drop_unapplied_changes():
    '''Forget about changes that have not been applied yet'''
    for settings in all_settings:
        settings.revert()


def get_css() -> str:
    '''Get CSS for current settings (to append to theme's 'gnome-shell.css' resource)'''

    css = "\n\n/* 'GDM Settings' App Provided CSS */\n"

    ### Background ###
    background_type = BackgroundType[appearance_settings['background-type']]
    background_image = appearance_settings['background-image']
    adjustment_strat = appearance_settings['bg-adjustment']
    if background_type is BackgroundType.image and background_image:
        css += "\n"
        css += ".login-dialog { background: transparent; }\n"
        css += "#lockDialogGroup {\n"
        css += "  background-image: url('resource:///org/gnome/shell/theme/background');\n"
        if adjustment_strat == 'zoom':
            css += "  background-position: center;\n"
            css += "  background-size: cover;\n"
        elif adjustment_strat == 'fit':
            css += "  background-position: center;\n"
            css += "  background-size: contain;\n"
            css += "  background-repeat: no-repeat;\n"
        elif adjustment_strat == 'center':
            css += "  background-position: center;\n"
            css += "  background-size: auto;\n"
            css += "  background-repeat: no-repeat;\n"
        else: # adjustment_strat == 'repeat':
            css += "  background-position: 0 0;\n"
            css += "  background-size: contain;\n"
            css += "  background-repeat: repeat;\n"
        css += "}\n"
    elif background_type is BackgroundType.gradient:
        css += "\n"
        css += ".login-dialog { background: transparent; }\n"
        css += "#lockDialogGroup {\n"
        css += f"  background-gradient-direction: {appearance_settings['gradient-direction']};\n"
        css += f"  background-gradient-start: {_safe_color(appearance_settings, 'background-color')};\n"
        css += f"  background-gradient-end: {_safe_color(appearance_settings, 'background-color-2')};\n"
        css += "}\n"
    elif background_type is BackgroundType.color:
        background_color = _safe_color(appearance_settings, 'background-color')
        css += "\n"
        css += ".login-dialog { background: transparent; }\n"
        css += "#lockDialogGroup { background-color: " + background_color + "; }\n"

    ### Top Bar ###
    def select_elem(elem:str='') -> str:
        if elem:
            return f"#panel .{elem}, #panel.login-screen .{elem}, #panel.unlock-screen .{elem}"
        else:
            return f"#panel, #panel.login-screen, #panel.unlock-screen"

    disable_arrows = top_bar_settings['disable-arrows']
    disable_rounded_corners = top_bar_settings['disable-rounded-corners']
    change_text_color = top_bar_settings['change-text-color']
    text_color = top_bar_settings['text-color']
    change_background_color = top_bar_settings['change-background-color']
    background_color = top_bar_settings['background-color']

    # Arrows
    if disable_arrows:
        css += "\n"
        css += select_elem("popup-menu-arrow") + " { width: 0px; }\n"
    # Rounded Corners
    if disable_rounded_corners:
        css += "\n"
        css +=  select_elem("panel-corner")
        css +=  " {\n"
        css += f"  -panel-corner-opacity: 0;\n"
        css +=  "}\n"
    # Text Color
    if change_text_color:
        css += "\n"
        css +=  select_elem('panel-button') + ",\n"
        css +=  select_elem('panel-button.clock-display') + " {\n"
        css += f"  color: {text_color};\n"
        css +=  "}\n"
    # Background Color
    if change_background_color:
        css += "\n"
        css +=  select_elem()
        css +=  " {\n"
        css += f"  background-color: {background_color};\n"
        css +=  "}\n"
        if not disable_rounded_corners:
            css += "\n"
            css +=  select_elem("panel-corner")
            css +=  " {\n"
            css += f"  -panel-corner-opacity: 1;\n"
            css += f"  -panel-corner-background-color: {background_color};\n"
            css +=  "}\n"

    # Large Welcome Message
    if (login_screen_settings['enable-welcome-message']
    and login_screen_settings['enlarge-welcome-message']):
        css += "\n"
        css += ".login-dialog-banner {\n"
        css += "  font-size: 1.5em;\n"
        css += "  font-weight: bold;\n"
        css += "}\n"

    return css


def _backup_default_shell_theme ():
    '''back up the default shell theme (if needed)'''

    logger.info(_("Backing up default shell theme …"))

    if gresource.is_unmodified(gresource.ShellGresourceFile):
        _commands.add(f"cp {gresource.ShellGresourceFile} {gresource.DefaultGresourceFile}")

    os.makedirs(env.TEMP_DIR, exist_ok=True)

    gresource.extract_default_theme(f'{env.TEMP_DIR}/default-pure')

    _commands.add(f"rm -rf {gresource.ThemesDir}/default-pure")
    _commands.add(f"mkdir -p {gresource.ThemesDir}")
    _commands.add(f"cp -r {env.TEMP_DIR}/default-pure -t {gresource.ThemesDir}")


def _gresource_apply():
    ''' Apply settings that require modification of 'gnome-shell-theme.gresource' file '''


    # If needed, back up the default shell theme

    pure_theme_not_exists = 'default-pure' not in shell_themes.theme_ids
    shell_gresource_is_stock = gresource.is_unmodified(gresource.ShellGresourceFile)

    if shell_gresource_is_stock or pure_theme_not_exists:
        _backup_default_shell_theme()


    # Apply shell theme settings

    theme_id = appearance_settings['shell-theme']
    theme_path = shell_themes.get_path(theme_id)
    shelldir   = os.path.join(theme_path, 'gnome-shell') if theme_path else None

    background_type = BackgroundType[appearance_settings['background-type']]
    background_image = None
    if background_type is BackgroundType.image:
        # Gradients are drawn with CSS here, so only images need a file
        background_image = _prepare_background_image()

    compiled_file = gresource.compile(shelldir,
          additional_css=get_css(),
        background_image=background_image
    )


    # We need to copy the compiled gresource file instead of moving it because the
    # copy gets correct SELinux context/label where applicable and prevents breakage
    # of GDM in such situations.
    _commands.add(f"install -m644 {compiled_file} {gresource.ShellGresourceFile}")

    if gresource.UbuntuGdmGresourceFile:
        name_of_alternative = os.path.basename(gresource.UbuntuGdmGresourceFile)
        _commands.add('update-alternatives --quiet --install'
                      f' {gresource.UbuntuGdmGresourceFile}'
                      f' {name_of_alternative}'
                      f' {gresource.ShellGresourceFile}'
                      ' 0')

        _commands.add('update-alternatives --quiet --set'
                      f' {name_of_alternative}'
                      f' {gresource.ShellGresourceFile}')


def _dconf_apply():
    ''' Apply settings that are applied through 'dconf' '''

    gdm_profile_contents = _get_gdm_profile_contents()
    temp_profile_path = f"{env.TEMP_DIR}/gdm-profile"
    if gdm_profile_contents is not None:
        with open(temp_profile_path, "w+") as temp_profile_file:
            temp_profile_file.write(gdm_profile_contents)

    temp_conf_path = f"{env.TEMP_DIR}/{os.path.basename(GDM_CONF_FILE)}"
    with open(temp_conf_path, "w+") as temp_conf_file:

        font = font_settings['font']
        hinting = font_settings['hinting']
        icon_theme = appearance_settings['icon-theme']
        time_format = top_bar_settings['time-format']
        cursor_size = pointing_settings['cursor-size']
        cursor_theme = appearance_settings['cursor-theme']
        accent_color = appearance_settings['accent-color']
        color_scheme = "prefer-light" if appearance_settings['light-mode'] else "default"
        show_date = str(top_bar_settings['show-date']).lower()
        show_seconds = str(top_bar_settings['show-seconds']).lower()
        show_weekday = str(top_bar_settings['show-weekday']).lower()
        antialiasing = font_settings['antialiasing']
        scaling_factor = font_settings['scaling-factor']
        show_battery_percentage = str(top_bar_settings['show-battery-percentage']).lower()

        gdm_conf_contents  =  "#-------- Interface ---------\n"
        gdm_conf_contents +=  "[org/gnome/desktop/interface]\n"
        gdm_conf_contents +=  "#----------------------------\n"
        gdm_conf_contents += f"accent-color='{accent_color}'\n"
        gdm_conf_contents += f"color-scheme='{color_scheme}'\n"
        gdm_conf_contents += f"cursor-theme='{cursor_theme}'\n"
        gdm_conf_contents += f"cursor-size={cursor_size}\n"
        gdm_conf_contents += f"icon-theme='{icon_theme}'\n"
        gdm_conf_contents += f"show-battery-percentage={show_battery_percentage}\n"
        gdm_conf_contents += f"clock-show-date={show_date}\n"
        gdm_conf_contents += f"clock-show-seconds={show_seconds}\n"
        gdm_conf_contents += f"clock-show-weekday={show_weekday}\n"
        gdm_conf_contents += f"clock-format='{time_format}'\n"
        gdm_conf_contents += f"font-name='{font}'\n"
        gdm_conf_contents += f"font-antialiasing='{antialiasing}'\n"
        gdm_conf_contents += f"font-hinting='{hinting}'\n"
        gdm_conf_contents += f"text-scaling-factor={scaling_factor}\n"
        gdm_conf_contents +=  "\n"

        accessibility_menu = str(accessibility_settings['always-show-accessibility-menu']).lower()

        gdm_conf_contents +=  "#---- Accessibility ----\n"
        gdm_conf_contents +=  "[org/gnome/desktop/a11y]\n"
        gdm_conf_contents +=  "#------------------------\n"
        gdm_conf_contents += f"always-show-universal-access-status={accessibility_menu}\n"
        gdm_conf_contents +=  "\n"

        sound_theme = sound_settings['theme']
        event_sounds = str(sound_settings['event-sounds']).lower()
        feedback_sounds = str(sound_settings['feedback-sounds']).lower()
        over_amplification = str(sound_settings['over-amplification']).lower()

        gdm_conf_contents +=  "#-------- Sound ---------\n"
        gdm_conf_contents +=  "[org/gnome/desktop/sound]\n"
        gdm_conf_contents +=  "#------------------------\n"
        gdm_conf_contents += f"theme-name='{sound_theme}'\n"
        gdm_conf_contents += f"event-sounds={event_sounds}\n"
        gdm_conf_contents += f"input-feedback-sounds={feedback_sounds}\n"
        gdm_conf_contents += f"allow-volume-above-100-percent={over_amplification}\n"
        gdm_conf_contents +=  "\n"

        pointer_acceleration = mouse_settings['pointer-acceleration']
        natural_scrolling = str(mouse_settings['natural-scrolling']).lower()
        mouse_speed = mouse_settings['speed']

        gdm_conf_contents +=  "#-------------- Mouse ---------------\n"
        gdm_conf_contents +=  "[org/gnome/desktop/peripherals/mouse]\n"
        gdm_conf_contents +=  "#------------------------------------\n"
        gdm_conf_contents += f"accel-profile='{pointer_acceleration}'\n"
        gdm_conf_contents += f"natural-scroll={natural_scrolling}\n"
        gdm_conf_contents += f"speed={mouse_speed}\n"
        gdm_conf_contents +=  "\n"

        touchpad_speed = touchpad_settings['speed']
        tap_to_click = str(touchpad_settings['tap-to-click']).lower()
        natural_scrolling = str(touchpad_settings['natural-scrolling']).lower()
        two_finger_scrolling = str(touchpad_settings['two-finger-scrolling']).lower()
        disable_while_typing = str(touchpad_settings['disable-while-typing']).lower()
        enable_touchpad = touchpad_settings['enable']
        disable_on_external_mouse = touchpad_settings['disable-on-external-mouse']

        gdm_conf_contents +=  "#-------------- Touchpad ---------------\n"
        gdm_conf_contents +=  "[org/gnome/desktop/peripherals/touchpad]\n"
        gdm_conf_contents +=  "#---------------------------------------\n"
        gdm_conf_contents += f"speed={touchpad_speed}\n"
        gdm_conf_contents += f"tap-to-click={tap_to_click}\n"
        gdm_conf_contents += f"natural-scroll={natural_scrolling}\n"
        gdm_conf_contents += f"two-finger-scrolling-enabled={two_finger_scrolling}\n"
        gdm_conf_contents += f"disable-while-typing={disable_while_typing}\n"
        if not enable_touchpad:
            gdm_conf_contents += f"send-events='disabled'\n"
        elif disable_on_external_mouse:
             gdm_conf_contents += f"send-events='disabled-on-external-mouse'\n"
        else:
             gdm_conf_contents += f"send-events='enabled'\n"


        gdm_conf_contents +=  "\n"

        power_button_action = power_settings['power-button-action']
        auto_power_saver = str(power_settings['auto-power-saver']).lower()
        dim_screen = str(power_settings['dim-screen']).lower()
        idle_delay = int(power_settings['idle-delay'] * 60) if power_settings['blank-screen'] else 0
        sleep_type_on_ac = 'suspend' if power_settings['suspend-on-ac'] else 'nothing'
        suspend_on_ac_delay = int(power_settings['suspend-on-ac-delay'] * 60)
        sleep_type_on_battery = 'suspend' if power_settings['suspend-on-battery'] else 'nothing'
        suspend_on_battery_delay = int(power_settings['suspend-on-battery-delay'] * 60)

        gdm_conf_contents +=  "#---------------- Power -----------------\n"
        gdm_conf_contents +=  "[org/gnome/settings-daemon/plugins/power]\n"
        gdm_conf_contents +=  "#----------------------------------------\n"
        gdm_conf_contents += f"power-button-action='{power_button_action}'\n"
        gdm_conf_contents += f"power-saver-profile-on-low-battery={auto_power_saver}\n"
        gdm_conf_contents += f"dim-screen={dim_screen}\n"
        gdm_conf_contents += f"sleep-inactive-ac-type='{sleep_type_on_ac}'\n"
        gdm_conf_contents += f"sleep-inactive-ac-timeout={suspend_on_ac_delay}\n"
        gdm_conf_contents += f"sleep-inactive-battery-type='{sleep_type_on_battery}'\n"
        gdm_conf_contents += f"sleep-inactive-battery-timeout={suspend_on_battery_delay}\n"
        gdm_conf_contents +=  "\n"
        gdm_conf_contents +=  "#--------------- Session ----------------\n"
        gdm_conf_contents +=  "[org/gnome/desktop/session]\n"
        gdm_conf_contents +=  "#----------------------------------------\n"
        gdm_conf_contents += f"idle-delay={idle_delay}\n"
        gdm_conf_contents +=  "\n"

        enabled = str(night_light_settings['enabled']).lower()
        temperature = round(night_light_settings['temperature'])
        schedule_automatic = str(night_light_settings['schedule-automatic']).lower()
        schedule_from  = night_light_settings['start-hour']
        schedule_from += night_light_settings['start-minute'] / 60
        schedule_to  = night_light_settings['end-hour']
        schedule_to += night_light_settings['end-minute'] / 60

        gdm_conf_contents +=  "#------------- Night Light --------------\n"
        gdm_conf_contents +=  "[org/gnome/settings-daemon/plugins/color]\n"
        gdm_conf_contents +=  "#----------------------------------------\n"
        gdm_conf_contents += f"night-light-enabled={enabled}\n"
        gdm_conf_contents += f"night-light-temperature=uint32 {temperature}\n"
        gdm_conf_contents += f"night-light-schedule-automatic={schedule_automatic}\n"
        gdm_conf_contents += f"night-light-schedule-from={schedule_from}\n"
        gdm_conf_contents += f"night-light-schedule-to={schedule_to}\n"
        gdm_conf_contents +=  "\n"

        enable_logo = login_screen_settings['enable-logo']
        logo = '/etc/gdm-logo' if enable_logo else ''
        logo_file = login_screen_settings['logo'].removeprefix(env.HOST_ROOT)
        enable_welcome_message = str(login_screen_settings['enable-welcome-message']).lower()
        # Escaped for a GVariant string in a dconf keyfile: backslashes first, and
        # line breaks too, so that the text can't end the value and add other keys
        welcome_message = (login_screen_settings['welcome-message']
                           .replace('\\', '\\\\').replace("'", "\\'").replace('\n', '\\n'))
        disable_restart_buttons = str(login_screen_settings['disable-restart-buttons']).lower()
        disable_user_list = str(login_screen_settings['disable-user-list']).lower()
        enable_fingerprint_authentication = (
            str(login_screen_settings['enable-fingerprint-authentication']).lower()
        )

        gdm_conf_contents +=  "#----- Login Screen ----\n"
        gdm_conf_contents +=  "[org/gnome/login-screen]\n"
        gdm_conf_contents +=  "#-----------------------\n"
        gdm_conf_contents += f"logo='{logo}'\n"
        gdm_conf_contents += f"banner-message-enable={enable_welcome_message}\n"
        gdm_conf_contents += f"banner-message-text='{welcome_message}'\n"
        gdm_conf_contents += f"disable-restart-buttons={disable_restart_buttons}\n"
        gdm_conf_contents += f"disable-user-list={disable_user_list}\n"
        gdm_conf_contents += (
            f"enable-fingerprint-authentication={enable_fingerprint_authentication}\n"
        )
        gdm_conf_contents +=  "\n"

        if has_ubuntu_login_screen_background():
            gdm_conf_contents += _get_ubuntu_background_conf()

        temp_conf_file.write(gdm_conf_contents)

    if enable_logo and logo_file:
        if not os.path.exists(logo_file):
            raise LogoImageNotFoundError(2, 'No such file', logo_file)

        logo_temp = os.path.join(env.TEMP_DIR, 'logo.temp')
        shutil.copy(logo_file, logo_temp)
        _commands.add(f"install -m644 '{logo_temp}' -T '{logo}'")

    # Files of other tools that sort after ours are kept:
    # we only warn about the keys they override.
    for path, section, key in get_overriding_keys(temp_conf_path):
        logger.warning("%s overrides [%s] %s set by GDM Settings", path, section, key)

    _commands.add(f"install -Dm644 '{temp_conf_path}' -t '{GDM_CONF_DIR}'")
    if gdm_profile_contents is not None:
        _commands.add(f"install -Dm644 '{temp_profile_path}' -T '{GDM_PROFILE_FILE}'")
    _commands.add("dconf update")


def apply() -> bool:
    ''' Apply all settings '''

    # On Ubuntu the greeter loads the Yaru theme GResource, not the one we would
    # patch, and the background is configurable through dconf instead.
    if not has_ubuntu_login_screen_background():
        _gresource_apply()
    _dconf_apply()

    result = _commands.run()

    if result:
        # When we change GDM shell theme it becomes the default theme but for the users
        # who didn't want to change shell theme for their session, we need to set it to a
        # pure/original version of the default shell theme
        # Note: We don't want to change user's shell theme if user set it explicitly to
        # default in order to match their GDM theme
        if user_settings := _GSettings('org.gnome.shell.extensions.user-theme'):
            if (user_settings['name'] == ''
            and main_settings["never-applied"]):
                user_settings['name'] = 'default-pure'

        main_settings["never-applied"] = False

        '''Save settings to GSettings of this app'''
        for settings in all_settings:
            settings.apply()

    return result


def apply_user_display_settings() -> bool:
    ''' Apply user's current display settings '''

    user_monitors_xml = os.path.join(env.XDG_CONFIG_HOME, 'monitors.xml')

    if not os.path.isfile(user_monitors_xml):
        raise FileNotFoundError(2, 'No such file or directory', user_monitors_xml)

    with open(user_monitors_xml) as monitors_xml:
        if monitors_xml.read() == '':
            raise FileNotFoundError(2, 'File is empty', user_monitors_xml)

    temp_monitors_xml = os.path.join(env.TEMP_DIR, 'monitors.xml')
    shutil.copyfile(user_monitors_xml, temp_monitors_xml)
    os.chmod(temp_monitors_xml, 0o644)

    if _is_gnome_49_or_newer():
        # GDM 49+ runs the greeter as dynamically allocated users, so there is
        # no fixed 'gdm' account to log in to (machinectl) or to own the file.
        _commands.add(['install', '-Dm644', temp_monitors_xml, '/etc/xdg/monitors.xml'])
    else:
        _commands.add(['machinectl', 'shell', f'{gresource.GdmUsername}@', '/usr/bin/env',
                         'gsettings', 'set', 'org.gnome.mutter', 'experimental-features',
                         '"[\'scale-monitor-framebuffer\']"',
                         '&>/dev/null',
                       ])
        _commands.add(['install', '-Dm644',
                         '-o', gresource.GdmUsername,
                         temp_monitors_xml,
                         f'~{gresource.GdmUsername}/.config/monitors.xml',
                       ])

    return _commands.run()


def reset() -> bool:
    if gresource.UbuntuGdmGresourceFile and gresource.ShellGresourceFile:
        name_of_alternative = os.path.basename(gresource.UbuntuGdmGresourceFile)
        # Only remove the alternative if it exists, otherwise 'sh -e' stops here
        _commands.add(f"if update-alternatives --list {name_of_alternative} 2>/dev/null"
                      f" | grep -qxF {gresource.ShellGresourceFile}; then"
                      f" update-alternatives --quiet --remove {name_of_alternative}"
                      f" {gresource.ShellGresourceFile}; fi")

    if (gresource.DefaultGresourceFile
    and os.path.exists(env.HOST_ROOT + gresource.DefaultGresourceFile)):
        _commands.add(['mv', '-f', gresource.DefaultGresourceFile, gresource.ShellGresourceFile])

    # The dconf profile is shared with GDM itself and other tools,
    # so it is kept. Only our own files are removed.
    _commands.add(f"rm -f {shlex.quote(GDM_CONF_FILE)}")
    _commands.add(f"rm -rf {shlex.quote(UBUNTU_BACKGROUND_DIR)}")
    _commands.add("dconf update")

    if _commands.run():

        for settings in all_settings:
            for key in settings.props.settings_schema.list_keys():
                settings.reset(key)
            settings.apply()

        return True

    return False


def _read_keyfile(path: str) -> set[tuple[str, str]]:
    '''Return the (section, key) pairs set in a dconf keyfile'''

    parser = ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str    # keep the case of key names
    try:
        parser.read(path)
    except (ParsingError, UnicodeDecodeError, OSError):
        return set()

    return {(section, key) for section in parser.sections() for key in parser[section]}


def get_overriding_keys(our_conf_path: str) -> list[tuple[str, str, str]]:
    '''
    Find keys we set that a file read after ours in the GDM dconf directory
    sets as well (dconf gives such files precedence).

    Returns a list of (file, section, key). Unlike older versions of this app,
    those files are not deleted: they belong to other tools.
    '''

    host_conf_dir = env.HOST_ROOT + GDM_CONF_DIR
    if not os.path.isdir(host_conf_dir):
        return []

    our_name = os.path.basename(GDM_CONF_FILE)
    our_keys = _read_keyfile(our_conf_path)

    # 'dconf update' reads the keyfiles in the directory itself (not 'locks/')
    # in byte order; later files win.
    later_files = sorted(
        filename for filename in os.listdir(host_conf_dir)
        if filename.encode() > our_name.encode()
        and os.path.isfile(os.path.join(host_conf_dir, filename))
    )

    overriding = []
    for filename in later_files:
        for section, key in sorted(our_keys & _read_keyfile(os.path.join(host_conf_dir, filename))):
            overriding.append((os.path.join(GDM_CONF_DIR, filename), section, key))

    return overriding
