"""A tiny always-on-top window with a focused text box. The e2e run types into it through the
real input gate, so a keystroke can never land in one of the person's own windows. It writes
the box's contents to the file named in argv[1] on every change, and exits when it is told
(a file named argv[1] + '.quit' appears) or after 3 minutes."""
import os
import sys
import time
import tkinter as tk

out = sys.argv[1]
root = tk.Tk()
root.title("e2e key target (do not type here)")
root.geometry("420x90+200+200")
root.attributes("-topmost", True)
var = tk.StringVar()
entry = tk.Entry(root, textvariable=var, font=("Consolas", 20))
entry.pack(fill="x", padx=10, pady=20)


def save(*_):
    with open(out, "w", encoding="utf8") as fh:
        fh.write(var.get())


var.trace_add("write", save)
save()
t0 = time.time()


def tick():
    if os.path.exists(out + ".quit") or time.time() - t0 > 180:
        root.destroy()
        return
    root.focus_force()
    entry.focus_force()
    root.after(200, tick)


root.after(100, tick)
root.mainloop()
