def destroy_tk_root(root):
    """Remove delayed callbacks before the next test runs Tk on the same thread."""
    # Tk.destroy deletes the Python command bound to a timer but Tcl can
    # still try to invoke it in another test's event loop (e.g. host status).
    for timer in root.tk.splitlist(root.tk.call("after", "info")):
        root.after_cancel(timer)
    root.destroy()
