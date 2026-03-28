from oauth2client.service_account import ServiceAccountCredentials

try:
    creds = ServiceAccountCredentials.from_json_keyfile_name(
        'credentials.json', 
        ["https://www.googleapis.com/auth/cloud-platform"]
    )
    print(f"File 'credentials.json' belongs to: {creds.service_account_email}")
except Exception as e:
    print(f"Error reading credentials: {e}")
