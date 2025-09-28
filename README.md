# ProjectView
Frontend for the Projectview website

## Prerequistes:
- Python3 and `pip`
- Python virtual environment manager `venv`
- Git

## Step 1: Accquire Repository:
Clone the repository onto the cloud machine so do something like:
```bash
git clone <repository-url>
cd <project-directory>
```

## Step 2: Setup Python environment:

### Step 1: Create a virtual environment
`python3 -m venv venv`

### Step 2: Activate the virtual environment
`source venv/bin/activate`

### Step 3: Install project dependencies:
`pip install -r requirements.txt`

## Step 3: Configure environment variables:

### 1. Create the .env file:
In the root directory of the project (same directory as `manage.py`), create a file called `.env`
with the following content:

```.dotenv
FIREBASE_API_KEY="AIzaSy..."
FIREBASE_AUTH_DOMAIN="your-project-id.firebaseapp.com"
FIREBASE_PROJECT_ID="your-project-id"
FIREBASE_STORAGE_BUCKET="your-project-id.appspot.com"
```

### 2. Add the Service Account Key
- Download the service account key from Firebase
- Put the JSON file in the root directory of your project
- name the file `serviceAccountKey.json`

## Step 4: Initial Django Setup
```bash
python manage.py makemigrations
python manage.py migrate
```

## Step 5: Run the Development Server

### 1. Run the Server
Use `0.0.0.0:8000` to make the server accessible from outside the VM
`python manage.py runserver 0.0.0.0:8000`

### 2. Configure GCP Firewall Rules
- Go to the GCP Console Firewall Page
- Click "Create Firewall Rule"
- Name: `allow-django-port-8000`
- Targets: `All instances in network` or specify VM using a network tag
- Source IPv4 Ranges: `0.0.0.0/0` (This allows from any access from any IP address)
- Protocols and Ports: Check `Specified Protocols and ports`, then check `TCP` and enter `8000` into the port field
- Click `Create`

### 3. Access your Application 
You can now access your running application in your browser by navigating to:
`http://<your-vm-external-ip>:8000`