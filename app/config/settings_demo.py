"""
Rename this file to settings.py
and replace all placeholder values
with actual credentials/configuration.
"""

import logging
import sys
import pyodbc

from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient

logger = logging.getLogger(__name__)

# AZURE KEY VAULT
# Fetch all sensitive credentials/secrets securely
try:
    credential = DefaultAzureCredential()

    kv = SecretClient(
        vault_url="https://jbrothers-keyvault.vault.azure.net/",
        credential=credential
    )

    # SQL Server password
    SQL_PASSWORD = kv.get_secret("AzureSQL-Password").value

    # SMTP / Mail service password
    MAIL_SERVICE_PASSWORD = kv.get_secret("Mail-Service-Password").value

    # Azure Blob Storage connection string
    BLOB_CONNECTION_STRING = kv.get_secret("market-data-blob-string").value

except Exception as e:
    logger.critical(f"Failed to fetch secrets from Azure Key Vault: {e}", exc_info=True)
    sys.exit(1)

#container name for blob storage
container_name = "data"

# Azure SQL Server hostname
server = ""

# Target database name
database = ""

# SQL authentication username
username = ""

# Main staging table for market data
table_name = ""

# SQL view used for reporting/export
view_name = ""


# EMAIL CONFIGURATION

# Sender email address used for SMTP
EMAIL_FROM = ""

# REPORT RECIPIENTS
recipients = [

    # "abc@jbrothers.com",
    # "xyz@jbrothers.com",

]