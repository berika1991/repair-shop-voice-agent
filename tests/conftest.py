import os
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["RETELL_API_KEY"] = "test-key"
os.environ["SMTP_HOST"] = ""
os.environ["STAFF_PASSWORD"] = "test-password"
