import logging

# Creating an MCP server raises the root logger to ERROR, which would hide our own warnings.
logging.getLogger("apex").setLevel(logging.WARNING)
