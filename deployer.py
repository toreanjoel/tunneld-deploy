import http.server
import socketserver
import os
import subprocess
import hmac
import hashlib
from datetime import datetime, timezone
import json
import threading
import time

# --- Configuration ---
PORT = int(os.environ.get("DEPLOY_PORT", 8080))
WEBHOOK_SECRET = os.environ.get("GITHUB_WEBHOOK_SECRET")

# Directories
HOME_DIR = "/home/pi"
TUNNELD_DIR = os.path.join(HOME_DIR, "tunneld")
TUNNELD_BUILD_DIR = os.path.join(HOME_DIR, "tunneld_build")
INSTALLER_DIR = os.path.join(HOME_DIR, "tunneld-installer")
RELEASES_DIR = os.path.join(INSTALLER_DIR, "releases")

LOG_FILE = "/var/log/deployer.log"

# --- CRITICAL: Global Lock ---
# This lock ensures only ONE build thread runs at a time.
BUILD_LOCK = threading.Lock()

def log_message(message):
    """Logs a message to the log file and prints to stdout."""
    # Print to console (captured by journalctl)
    print(message, flush=True) 
    # Append to file
    try:
        with open(LOG_FILE, "a") as f:
            f.write(f"{datetime.now(timezone.utc).isoformat()} - {message}\n")
    except PermissionError:
        print(f"ERROR: Cannot write to {LOG_FILE}. Check permissions.")

def run_command(command, cwd):
    """Executes a shell command and logs its output."""
    log_message(f"Running command: '{' '.join(command)}' in '{cwd}'")
    
    # We use sudo for docker commands if needed, but here we assume the user 
    # runs the script as 'pi' and the script contains 'sudo' calls internally.
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True)
    
    if result.returncode != 0:
        error_message = f"Error running command: {' '.join(command)}\n" \
                        f"STDOUT:\n{result.stdout}\n" \
                        f"STDERR:\n{result.stderr}"
        log_message(error_message)
        raise subprocess.CalledProcessError(result.returncode, command, output=result.stdout, stderr=result.stderr)
    
    log_message(f"Command successful: {' '.join(command)}\nSTDOUT:\n{result.stdout}")
    return result.stdout

class DeployerHttpRequestHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path == '/build':
            # 1. Verify Signature
            if WEBHOOK_SECRET:
                try:
                    signature_header = self.headers.get('X-Hub-Signature-256')
                    if not signature_header:
                        self.send_response(403)
                        self.end_headers()
                        self.wfile.write(b"Forbidden: X-Hub-Signature-256 header is required.")
                        return

                    content_length = int(self.headers['Content-Length'])
                    post_data = self.rfile.read(content_length)
                    sha256 = hmac.new(WEBHOOK_SECRET.encode('utf-8'), post_data, hashlib.sha256)
                    if not hmac.compare_digest("sha256=" + sha256.hexdigest(), signature_header):
                        self.send_response(403)
                        self.end_headers()
                        self.wfile.write(b"Forbidden: Invalid signature.")
                        return
                except Exception as e:
                    log_message(f"Signature error: {e}")
                    self.send_response(500)
                    self.end_headers()
                    return

            # 2. CRITICAL: Check if a build is already running
            if BUILD_LOCK.locked():
                log_message("⚠️  Incoming request ignored: Build already in progress.")
                # We return 200 OK so GitHub considers the webhook "delivered" and doesn't retry later.
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"Skipped: A build is already running.")
                return

            # 3. Respond immediately (The "Accepted" you see in curl)
            self.send_response(202)
            self.end_headers()
            self.wfile.write(b"Accepted: Build process started in background.")

            # 4. Start the background thread
            threading.Thread(target=self._execute_deployment_in_background).start()

        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'Not Found')

    def _execute_deployment_in_background(self):
        """Attempts to acquire lock and run deployment."""
        # Use non-blocking acquire just to be safe against race conditions
        if BUILD_LOCK.acquire(blocking=False):
            try:
                self.execute_deployment()
            except Exception as e:
                log_message(f"CRITICAL FAILURE in build thread: {e}")
            finally:
                BUILD_LOCK.release()
                log_message("--- Build lock released. Ready for next request. ---")
        else:
            # This happens only if two requests hit the server at the EXACT same microsecond.
            log_message("Race condition caught: Build skipped because lock was acquired by another thread.")

    def execute_deployment(self):
        """The actual logic that takes time."""
        log_message("--- Starting Deployment Sequence ---")

        # --- STEP 1: PREPARE SOURCE (TUNNELD) ---
        log_message(f"Creating/Updating '{TUNNELD_DIR}'...")
        if not os.path.exists(TUNNELD_DIR):
             run_command(["git", "clone", "https://github.com/YOUR_USER/tunneld.git", TUNNELD_DIR], cwd=HOME_DIR)
        
        os.chdir(TUNNELD_DIR)
        
        # Safe Git Update: Stash -> Fetch -> Reset
        try:
            run_command(["git", "stash"], cwd=TUNNELD_DIR)
        except subprocess.CalledProcessError:
            pass # Ignore if nothing to stash
        
        run_command(["git", "checkout", "main"], cwd=TUNNELD_DIR)
        run_command(["git", "fetch", "--all"], cwd=TUNNELD_DIR)
        run_command(["git", "reset", "--hard", "origin/main"], cwd=TUNNELD_DIR)

        # --- STEP 2: RUN THE BUILD SCRIPT ---
        build_script = os.path.join(TUNNELD_DIR, "build_release.sh")
        if not os.path.exists(build_script):
            raise FileNotFoundError(f"Build script not found: {build_script}")
            
        os.chmod(build_script, 0o755)
        log_message(f"Executing: {build_script}")
        run_command([build_script], cwd=TUNNELD_DIR)

        # --- STEP 3: PREPARE DESTINATION (INSTALLER REPO) ---
        # MOVED UP: We must update the repo *before* we copy new files into it
        log_message("Updating Installer Repo (before copy)...")
        os.chdir(INSTALLER_DIR)
        
        try:
            run_command(["git", "stash"], cwd=INSTALLER_DIR)
        except subprocess.CalledProcessError:
            pass

        run_command(["git", "fetch", "--all"], cwd=INSTALLER_DIR)
        run_command(["git", "checkout", "main"], cwd=INSTALLER_DIR)
        run_command(["git", "reset", "--hard", "origin/main"], cwd=INSTALLER_DIR)

        # --- STEP 4: MOVE ARTIFACTS ---
        # Now we copy the files. Because we already did 'git reset' in Step 3, these files stay safe.
        log_message("Moving artifacts...")
        files_to_copy = ["checksums.txt", "metadata.json", "tunneld-pre-alpha.tar.gz"]
        
        if not os.path.exists(RELEASES_DIR):
            os.makedirs(RELEASES_DIR)

        for fname in files_to_copy:
            src = os.path.join(TUNNELD_BUILD_DIR, fname)
            dst = os.path.join(RELEASES_DIR, fname)
            if os.path.exists(src):
                run_command(["cp", src, dst], cwd=TUNNELD_BUILD_DIR)
            else:
                raise FileNotFoundError(f"Expected artifact missing: {src}")

        # --- STEP 5: COMMIT AND PUSH ---
        log_message("Committing changes...")
        os.chdir(INSTALLER_DIR) # Ensure we are in the right dir

        run_command(["git", "add", "releases/"], cwd=INSTALLER_DIR)
        
        status = run_command(["git", "status", "--porcelain"], cwd=INSTALLER_DIR)
        if status.strip():
            ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            run_command(["git", "commit", "-m", f"chore: update build {ts}"], cwd=INSTALLER_DIR)
            run_command(["git", "push", "origin", "main"], cwd=INSTALLER_DIR)
            log_message("--- SUCCESS: Changes pushed to installer repo. ---")
        else:
            log_message("--- SUCCESS: Build done, but no changes detected in artifacts. ---")

if __name__ == "__main__":
    # Ensure Log File Exists
    if not os.path.exists(LOG_FILE):
        try:
            with open(LOG_FILE, "w") as f: pass
        except:
            print(f"Make sure to create {LOG_FILE} and chown it to pi!")

    # ThreadingMixIn enables the server to handle the request in a thread,
    # but our manual logic above handles the heavy build thread. 
    # This MixIn ensures the HTTP response itself doesn't block other HTTP requests (like health checks).
    class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
        pass

    log_message(f"Server listening on port {PORT}...")
    with ThreadedTCPServer(("", PORT), DeployerHttpRequestHandler) as httpd:
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            httpd.shutdown()