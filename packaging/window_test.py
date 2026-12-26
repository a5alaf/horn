"""Opens every page of the window once. build.sh runs it on a screen in memory: any error fails the build."""
import sys

sys.path.insert(0, "/src")
sys.dont_write_bytecode = True
import horn_gui  # noqa: E402
from gi.repository import GLib, Gtk  # noqa: E402


def start(app):
    window = horn_gui.Window(app)
    window.present()
    rows = iter(lambda n=iter(range(99)): window.nav.get_row_at_index(next(n)), None)

    def next_page():
        row = next(rows, None)
        if row:
            window.nav.select_row(row)
        else:
            print("every page opened")
            app.quit()
        return bool(row)
    GLib.timeout_add(150, next_page)


app = Gtk.Application(application_id="local.horn.Test")
app.connect("activate", start)
app.run([])
