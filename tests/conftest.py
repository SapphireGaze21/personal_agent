"""Keep tests offline: real environment values win over .env, so set these before config loads."""

import os

os.environ["DATA_MODE"] = "files"  # never read the developer's real Gmail or calendar
os.environ["GROQ_API_KEY"] = ""    # never call the live LLM
