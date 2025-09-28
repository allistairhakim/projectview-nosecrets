import os
from dotenv import load_dotenv

# Imports for both libraries
import pyrebase
import firebase_admin
from firebase_admin import credentials, firestore, storage as admin_storage, auth as admin_auth

load_dotenv()

# --- 1. Client SDK (Pyrebase for Sign-In/Sign-Up) ---
# This is used for all password-based authentication from the user.
client_config = {
    "apiKey": os.environ.get('FIREBASE_API_KEY'),
    "authDomain": os.environ.get('FIREBASE_AUTH_DOMAIN'),
    "projectId": os.environ.get('FIREBASE_PROJECT_ID'),
    "storageBucket": os.environ.get('FIREBASE_STORAGE_BUCKET'),
    "databaseURL": f"https://{os.environ.get('FIREBASE_PROJECT_ID')}.firebaseio.com",
}
firebase_client_app = pyrebase.initialize_app(client_config)
# Use this object for signing users in, up, and resetting passwords
auth_client = firebase_client_app.auth()


# --- 2. Admin SDK (Service Account for Data & Management) ---
# This is used for all trusted backend operations.
SERVICE_ACCOUNT_KEY = os.path.join(os.path.dirname(__file__), '..', 'serviceAccountKey.json')

if not firebase_admin._apps:
    cred = credentials.Certificate(SERVICE_ACCOUNT_KEY)
    firebase_admin.initialize_app(cred, {
        'storageBucket': os.environ.get('FIREBASE_STORAGE_BUCKET')
    })

# Use this for Firestore database operations
firestore_db = firestore.client()
# Use this for Cloud Storage operations (uploads, downloads)
bucket = admin_storage.bucket()
# Use this for user management (e.g., setting custom roles)
auth_admin = admin_auth