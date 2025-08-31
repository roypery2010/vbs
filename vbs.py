#!/usr/bin/env python3
import os
import subprocess
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
import sys
from collections import defaultdict, deque

BUILD_STATE_FILE = ".vbs_state.json"

# --------------------------
# Classes
# --------------------------
class Build:
    def __init__(self, name, source=None, output="", flags="", depends=None, pre="", post=""):
        self.name = name
        self.source = source or []
        self.output = output
        self.flags = flags
        self.depends = depends or []
        self.pre = pre
        self.post = post

class Clean:
    def __init__(self, name, targets=None, cmd=""):
        self.name = name
        self.targets = targets or []
        self.cmd = cmd

# --------------------------
# Parsing VBSfile
# --------------------------
def parse_vbsfile(path):
    builds, cleans = {}, {}
    current = None
    with open(path, "r") as f:
        for line in f:
            line = line.strip()
            if line == "" or line.startswith("#"): continue
            if line.startswith("build "):
                name = line[len("build "):].split("{")[0].strip()
                current = Build(name)
            elif line.startswith("clean "):
                name = line[len("clean "):].split("{")[0].strip()
                current = Clean(name)
            elif line.startswith("source:") and isinstance(current, Build):
                current.source = line[len("source:"):].strip().split()
            elif line.startswith("output:") and isinstance(current, Build):
                current.output = line[len("output:"):].strip()
            elif line.startswith("flags:") and isinstance(current, Build):
                current.flags = line[len("flags:"):].strip()
            elif line.startswith("depends:") and isinstance(current, Build):
                current.depends = line[len("depends:"):].strip().split()
            elif line.startswith("pre:") and isinstance(current, Build):
                current.pre = line[len("pre:"):].strip()
            elif line.startswith("post:") and isinstance(current, Build):
                current.post = line[len("post:"):].strip()
            elif line.startswith("targets:") and isinstance(current, Clean):
                current.targets = line[len("targets:"):].strip().split()
            elif line.startswith("cmd:") and isinstance(current, Clean):
                current.cmd = line[len("cmd:"):].strip()
            elif line.startswith("}") and current:
                if isinstance(current, Build):
                    builds[current.name] = current
                elif isinstance(current, Clean):
                    cleans[current.name] = current
                current = None
    return builds, cleans

# --------------------------
# Build State
# --------------------------
def load_build_state():
    if os.path.exists(BUILD_STATE_FILE):
        with open(BUILD_STATE_FILE, "r") as f:
            return json.load(f)
    return {}

def save_build_state(state):
    with open(BUILD_STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)

def file_modified(file, state):
    mtime = os.path.getmtime(file)
    return state.get(file, 0) != mtime

def update_state(file, state):
    state[file] = os.path.getmtime(file)

# --------------------------
# Helpers
# --------------------------
def run_cmd(cmd):
    print(f"[CMD] {cmd}")
    result = subprocess.run(cmd, shell=True)
    return result.returncode == 0

def compile_file(src, flags=""):
    obj_file = src + ".o"
    cmd = f"v -c {src} -o {obj_file} {flags}"
    if run_cmd(cmd):
        return obj_file
    return None

def build_single_target(build, state):
    # Run pre command
    if build.pre and not run_cmd(build.pre):
        return False, build.name

    # Compile source files
    compile_list = []
    for src in build.source:
        if not os.path.exists(src):
            print(f"Error: Source file {src} does not exist")
            return False, build.name
        if file_modified(src, state) or not os.path.exists(src + ".o"):
            compile_list.append(src)

    obj_files = []
    if compile_list:
        futures = []
        with ThreadPoolExecutor(max_workers=os.cpu_count()) as executor:
            for src in compile_list:
                futures.append(executor.submit(compile_file, src, build.flags))
            for f in as_completed(futures):
                obj = f.result()
                if obj is None:
                    print(f"Compilation failed for {build.name}")
                    return False, build.name
                obj_files.append(obj)
    else:
        obj_files = [src + ".o" for src in build.source]

    # Link
    cmd_link = f"v " + " ".join(obj_files) + f" -o {build.output}"
    if not run_cmd(cmd_link):
        return False, build.name

    # Update build state
    for src in build.source:
        update_state(src, state)

    # Post command
    if build.post and not run_cmd(build.post):
        return False, build.name

    print(f"[OK] Built {build.name} -> {build.output}")
    return True, build.name

# --------------------------
# Parallel Target Builder
# --------------------------
def build_all_parallel(builds, state):
    # Build dependency graph
    indegree = defaultdict(int)
    dependents = defaultdict(list)
    for name, build in builds.items():
        for dep in build.depends:
            indegree[name] += 1
            dependents[dep].append(name)

    # Queue of targets ready to build
    queue = deque([name for name in builds if indegree[name] == 0])
    built = set()

    with ThreadPoolExecutor(max_workers=os.cpu_count()) as executor:
        futures = {}
        while queue or futures:
            # Submit ready targets
            while queue:
                name = queue.popleft()
                build = builds[name]
                futures[executor.submit(build_single_target, build, state)] = name

            # Wait for any target to finish
            done, _ = as_completed(futures), None
            for future in done:
                success, target_name = future.result()
                del futures[future]
                if not success:
                    print(f"[FAIL] Build failed for {target_name}")
                    sys.exit(1)
                built.add(target_name)
                # Reduce indegree of dependents
                for dep_name in dependents[target_name]:
                    indegree[dep_name] -= 1
                    if indegree[dep_name] == 0:
                        queue.append(dep_name)
                break  # process one finished at a time to allow dynamic queue update

# --------------------------
# Clean
# --------------------------
def clean_target(clean_name, builds, cleans):
    clean = cleans.get(clean_name)
    if not clean:
        print(f"Error: Clean target {clean_name} not found")
        return

    if clean.cmd:
        run_cmd(clean.cmd)

    for target_name in clean.targets:
        build = builds.get(target_name)
        if build:
            if os.path.exists(build.output):
                os.remove(build.output)
                print(f"Removed {build.output}")
            for src in build.source:
                obj_file = src + ".o"
                if os.path.exists(obj_file):
                    os.remove(obj_file)
                    print(f"Removed {obj_file}")
    print(f"[OK] Clean target {clean_name}")

# --------------------------
# Main
# --------------------------
def main():
    builds, cleans = parse_vbsfile("VBSfile")
    state = load_build_state()

    if len(sys.argv) > 1 and sys.argv[1] == "clean":
        if len(sys.argv) == 2:
            for cname in cleans:
                clean_target(cname, builds, cleans)
        else:
            clean_target(sys.argv[2], builds, cleans)
    else:
        build_all_parallel(builds, state)
        save_build_state(state)

if __name__ == "__main__":
    main()
