import hashlib, json, os, re, subprocess, threading, queue, urllib.request, urllib.error, zipfile, tkinter as tk
from tkinter import ttk, filedialog, messagebox

MODRINTH = "https://api.modrinth.com/v2"
UA = "MC-Mod-Scanner-GUI/1.0"

def api_json(url, data=None, headers=None):
    h = {"User-Agent": UA, "Accept": "application/json"}
    if headers: h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=18) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception as e:
        return 0, {"error": str(e)}

def find_mods_folder():
    """Find the active Java Minecraft instance, including custom launcher profiles."""
    if os.name == "nt":
        ps = r"""
        $items = Get-CimInstance Win32_Process | Where-Object {
          $_.Name -match '^javaw?\.exe$'
        } | Select-Object ProcessId, CommandLine
        foreach ($item in $items) {
          if ($item.CommandLine) {
            Write-Output ("PID=" + $item.ProcessId)
            Write-Output $item.CommandLine
            Write-Output "----"
          }
        }
        """
        try:
            output = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command", ps],
                text=True, stderr=subprocess.DEVNULL, timeout=10
            )
            candidates = []
            for block in output.split("----"):
                # Prefer explicit Minecraft process command lines.
                if not block.strip():
                    continue
                low = block.lower()
                if not any(x in low for x in (
                    "net.minecraft", "minecraft", "fabric", "forge",
                    "legacy-profile", ".ogulniega"
                )):
                    continue

                # Launchers use several spellings for the game directory.
                patterns = [
                    r'--gameDir(?:=|\s+)(?:"([^"]+)"|([^\s"]+))',
                    r'-D(?:minecraft|game)\.gameDir=(?:"([^"]+)"|([^\s"]+))',
                    r'-Duser\.dir=(?:"([^"]+)"|([^\s"]+))',
                ]
                for pattern in patterns:
                    m = re.search(pattern, block, re.IGNORECASE)
                    if m:
                        value = next((g for g in m.groups() if g), None)
                        if value:
                            value = value.replace("\\\\", "\\")
                            candidate = os.path.join(value, "mods")
                            if os.path.isdir(candidate):
                                candidates.append(candidate)

                # Legacy/custom clients commonly keep their instance under AppData/Roaming.
                paths = re.findall(r'([A-Za-z]:\\[^"\r\n]*?(?:legacy-profile|\.ogulniega)[^"\r\n]*)', block, re.IGNORECASE)
                for value in paths:
                    value = value.rstrip(" ,;)")
                    for suffix in ("\\mods", "\\"):
                        candidate = value if value.lower().endswith("\\mods") else os.path.join(value, "mods")
                        if os.path.isdir(candidate):
                            candidates.append(candidate)
                            break

            if candidates:
                # Deduplicate while preserving priority/order.
                return list(dict.fromkeys(candidates))[0]
        except Exception:
            pass

    # Common custom legacy profile and standard Minecraft locations.
    roaming = os.environ.get("APPDATA", "")
    guesses = [
        os.path.join(roaming, ".ogulniega", "legacy-profile", "mods") if roaming else "",
        os.path.join(roaming, ".minecraft", "mods") if roaming else "",
    ]
    for folder in guesses:
        if folder and os.path.isdir(folder):
            return folder
    return ""

def sha1_file(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""): h.update(chunk)
    return h.hexdigest()

def mod_details(path):
    lines = []
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            if "fabric.mod.json" in names:
                d = json.loads(z.read("fabric.mod.json").decode("utf-8"))
                lines.append("Fabric: " + str(d.get("name") or d.get("id") or "mod"))
            if "quilt.mod.json" in names:
                d = json.loads(z.read("quilt.mod.json").decode("utf-8"))
                q = d.get("quilt_loader", {})
                lines.append("Quilt: " + str(q.get("metadata", {}).get("name") or q.get("id") or "mod"))
            if "META-INF/mods.toml" in names:
                raw = z.read("META-INF/mods.toml").decode("utf-8", "replace")
                ids = re.findall(r'modId\s*=\s*"([^"]+)"', raw)
                if ids: lines.append("Forge: " + ", ".join(ids[:3]))
    except Exception: lines.append("Nie odczytano metadanych JAR")
    return " | ".join(lines)

def murmur2(data):
    m, r = 0x5BD1E995, 24
    length, h, i = len(data), 1 ^ len(data), 0
    remaining = length
    while remaining >= 4:
        k = data[i] | data[i+1]<<8 | data[i+2]<<16 | data[i+3]<<24
        k = (k*m)&0xffffffff; k ^= k>>r; k = (k*m)&0xffffffff
        h = (h*m)&0xffffffff; h ^= k
        i += 4; remaining -= 4
    if remaining == 3: h ^= data[i+2]<<16
    if remaining >= 2: h ^= data[i+1]<<8
    if remaining >= 1: h ^= data[i]; h = (h*m)&0xffffffff
    h ^= h>>13; h = (h*m)&0xffffffff; h ^= h>>15
    return h

def cf_fingerprint(path):
    with open(path, "rb") as f: raw = f.read()
    return murmur2(bytes(b for b in raw if b not in (9, 10, 13, 32)))

def modrinth_lookup(digest):
    status, data = api_json(f"{MODRINTH}/version_file/{digest}?algorithm=sha1")
    if status == 200 and data:
        pid = data.get("project_id")
        if pid:
            _, project = api_json(f"{MODRINTH}/project/{pid}")
            return "FOUND", (project or {}).get("title") or (project or {}).get("slug") or pid
        return "FOUND", "Plik rozpoznany w Modrinth"
    if status == 404: return "MISS", ""
    return "ERROR", (data or {}).get("error") or f"HTTP {status}"

def curseforge_lookup(paths, key):
    if not key: return {}, "CurseForge pominięto — brak klucza API"
    fps = [cf_fingerprint(p) for p in paths]
    body = json.dumps({"fingerprints": fps}).encode()
    status, data = api_json("https://api.curseforge.com/v1/fingerprints", body,
        {"x-api-key": key, "Content-Type": "application/json"})
    if status != 200 or not data:
        return {}, "CurseForge: błąd API/klucza"
    found = {}
    for item in (data.get("data") or {}).get("exactMatches", []):
        f = item.get("file") or {}; mod = f.get("mod") or {}
        if f.get("fileFingerprint") is not None:
            found[f["fileFingerprint"]] = mod.get("name") or "Plik CurseForge"
    return found, "CurseForge sprawdzone"

class App:
    def __init__(self, root):
        self.root = root; self.root.title("MC Mod Scanner"); self.root.geometry("940x610")
        self.root.minsize(760, 480); self.root.configure(bg="#111318")
        self.events = queue.Queue(); self.running = False
        self.folder = tk.StringVar(value=find_mods_folder()); self.key = tk.StringVar()
        self.build(); self.root.after(120, self.poll)

    def build(self):
        st = ttk.Style(); st.theme_use("clam")
        st.configure("Treeview", background="#1b1e26", foreground="#e9eaf0", fieldbackground="#1b1e26", rowheight=27, borderwidth=0)
        st.configure("Treeview.Heading", background="#292e3a", foreground="white", font=("Segoe UI", 9, "bold"))
        st.map("Treeview", background=[("selected", "#414967")])
        st.configure("TProgressbar", troughcolor="#292d38", background="#8b5cf6")
        head = tk.Frame(self.root, bg="#171a22", padx=20, pady=15); head.pack(fill="x")
        tk.Label(head, text="MC MOD SCANNER", bg="#171a22", fg="white", font=("Segoe UI", 20, "bold")).pack(anchor="w")
        tk.Label(head, text="Skan aktywnego profilu Java + podfolderów mods • Modrinth / CurseForge", bg="#171a22", fg="#aeb4c2", font=("Segoe UI", 9)).pack(anchor="w")
        c = tk.Frame(self.root, bg="#111318", padx=20, pady=13); c.pack(fill="x")
        tk.Label(c, text="Folder mods", bg="#111318", fg="#e9eaf0", font=("Segoe UI", 9, "bold")).grid(row=0, column=0, sticky="w")
        tk.Entry(c, textvariable=self.folder, bg="#20232c", fg="white", insertbackground="white", relief="flat").grid(row=1, column=0, sticky="ew", ipady=8, pady=5)
        tk.Button(c, text="Przeglądaj", command=self.browse, bg="#303542", fg="white", relief="flat", padx=14).grid(row=1, column=1, padx=(8,0))
        tk.Label(c, text="Klucz API CurseForge (opcjonalny)", bg="#111318", fg="#e9eaf0", font=("Segoe UI", 9, "bold")).grid(row=2, column=0, sticky="w", pady=(8,0))
        tk.Entry(c, textvariable=self.key, show="•", bg="#20232c", fg="white", insertbackground="white", relief="flat").grid(row=3, column=0, sticky="ew", ipady=8, pady=5)
        tk.Label(c, text="Modrinth działa bez klucza. CurseForge wymaga własnego klucza API.", bg="#111318", fg="#8992a3", font=("Segoe UI", 8)).grid(row=4, column=0, sticky="w")
        c.columnconfigure(0, weight=1)
        a = tk.Frame(self.root, bg="#111318", padx=20); a.pack(fill="x")
        self.start = tk.Button(a, text="▶  START SCAN", command=self.scan, bg="#7c3aed", fg="white", activebackground="#6d28d9", relief="flat", font=("Segoe UI", 10, "bold"), padx=22, pady=10)
        self.start.pack(side="left")
        self.bar = ttk.Progressbar(a, mode="determinate"); self.bar.pack(side="left", fill="x", expand=True, padx=(14,0))
        frame = tk.Frame(self.root, bg="#111318", padx=20, pady=14); frame.pack(fill="both", expand=True)
        cols = ("file", "status", "source", "info")
        self.table = ttk.Treeview(frame, columns=cols, show="headings")
        for col, title, width in [("file","PLIK MODA",235),("status","WYNIK",155),("source","BAZA",105),("info","INFORMACJE",350)]:
            self.table.heading(col, text=title); self.table.column(col, width=width, minwidth=100)
        sb = ttk.Scrollbar(frame, orient="vertical", command=self.table.yview); self.table.configure(yscrollcommand=sb.set)
        self.table.pack(side="left", fill="both", expand=True); sb.pack(side="right", fill="y")
        self.table.tag_configure("ok", foreground="#75e0a0"); self.table.tag_configure("unknown", foreground="#ffbd69"); self.table.tag_configure("error", foreground="#ff7777")
        foot = tk.Frame(self.root, bg="#171a22", padx=20, pady=10); foot.pack(fill="x")
        self.summary = tk.Label(foot, text="Wybierz folder i kliknij START SCAN.", bg="#171a22", fg="#c2c7d2", font=("Segoe UI", 9)); self.summary.pack(anchor="w")
        tk.Label(foot, text="Brak wyniku w bazie nie oznacza cheata ani wirusa — mod może być prywatny lub zmodyfikowany.", bg="#171a22", fg="#9299a8", font=("Segoe UI", 8)).pack(anchor="w", pady=(4,0))

    def browse(self):
        folder = filedialog.askdirectory(title="Wybierz folder mods")
        if folder: self.folder.set(folder)

    def scan(self):
        if self.running: return
        folder = self.folder.get().strip().strip('"')
        if not os.path.isdir(folder):
            messagebox.showerror("Folder nie znaleziony", "Wybierz poprawny folder mods."); return
        # Some custom clients keep mods in subfolders, so scan recursively.
        paths = []
        for current, dirs, files in os.walk(folder):
            dirs[:] = [d for d in dirs if d.lower() not in ("cache", "logs", "versions")]
            for filename in files:
                if filename.lower().endswith(".jar"):
                    paths.append(os.path.join(current, filename))
        paths.sort(key=str.lower)
        if not paths:
            messagebox.showinfo("Brak modów", "W folderze nie znaleziono plików .jar."); return
        self.running = True; self.start.configure(state="disabled", text="SKANOWANIE...")
        for item in self.table.get_children(): self.table.delete(item)
        self.bar["value"] = 0; self.bar["maximum"] = len(paths)
        self.summary.configure(text=f"Znaleziono {len(paths)} plików. Skanowanie...")
        threading.Thread(target=self.worker, args=(paths, self.key.get().strip()), daemon=True).start()

    def worker(self, paths, key):
        cf, cf_msg = curseforge_lookup(paths, key); self.events.put(("msg", cf_msg))
        ok = unknown = errors = 0
        for i, path in enumerate(paths, 1):
            name = os.path.basename(path)
            try:
                state, label = modrinth_lookup(sha1_file(path))
                cf_label = cf.get(cf_fingerprint(path)) if key else None
                if state == "FOUND":
                    status, source, info, tag = "ROZPOZNANY HASH", "Modrinth", label, "ok"; ok += 1
                elif cf_label:
                    status, source, info, tag = "ROZPOZNANY HASH", "CurseForge", cf_label, "ok"; ok += 1
                elif state == "MISS":
                    status, source, info, tag = "NIEZNANY HASH", "Brak wyniku", "Nie znaleziono identycznego pliku", "unknown"; unknown += 1
                else:
                    status, source, info, tag = "BŁĄD SPRAWDZANIA", "API / sieć", label, "error"; errors += 1
                details = mod_details(path)
                if details: info = (info + " | " + details)[:230]
                self.events.put(("row", (name,status,source,info,tag), i))
            except Exception as e:
                errors += 1; self.events.put(("row",(name,"BŁĄD ODCZYTU","Plik lokalny",str(e)[:180],"error"),i))
        self.events.put(("done",(ok,unknown,errors,len(paths))))

    def poll(self):
        try:
            while True:
                ev = self.events.get_nowait()
                if ev[0] == "msg": self.summary.configure(text=ev[1] + " — skanowanie...")
                elif ev[0] == "row":
                    row, i = ev[1], ev[2]; self.table.insert("", "end", values=row[:4], tags=(row[4],))
                    self.bar["value"] = i; self.summary.configure(text=f"Sprawdzono {i} plików...")
                elif ev[0] == "done":
                    ok, unknown, errors, total = ev[1]; self.running = False
                    self.start.configure(state="normal", text="▶  START SCAN")
                    self.summary.configure(text=f"Koniec: {total} plików | Rozpoznane: {ok} | Nieznane: {unknown} | Błędy: {errors}")
        except queue.Empty: pass
        self.root.after(120, self.poll)

if __name__ == "__main__":
    window = tk.Tk()
    App(window)
    window.mainloop()
