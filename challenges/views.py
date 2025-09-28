from django.shortcuts import render, redirect
from django.contrib import messages
from firebase.firebase_config import  firestore_db, bucket
from .forms import ProjectChallengeForm
import datetime
import uuid

from accounts.models import RecruiterProfile, CandidateProfile
from firebase.firebase_config import bucket # Import the bucket object
from datetime import timedelta

import io
import os
import requests
import zipfile
from django.http import HttpResponse

# Create your views here.

# --- View for Recruiters to Create a Project ---
def create_project(request):
    # Add a decorator here to ensure only recruiters can access this
    if request.method == 'POST':
        form = ProjectChallengeForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            # Convert date to string for JSON serialization
            data['deadline'] = data['deadline'].strftime('%Y-%m-%d')
            data['created_at'] = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            data['recruiter_uid'] = request.session.get('firebase_uid') # Link to recruiter

            # Add the project to the 'projects' collection in Firestore
            firestore_db.collection('projects').add(data)

            messages.success(request, 'Project challenge created successfully!')
            return redirect('project_list')
    else:
        form = ProjectChallengeForm()

    return render(request, 'projects/create_project.html', {'form': form})

# --- View to List All Projects ---
def project_list(request):
    uid = request.session.get('firebase_uid')
    # Check if the logged-in user is a candidate
    is_candidate = CandidateProfile.objects.filter(firebase_uid=uid).exists() if uid else False

    projects_ref = firestore_db.collection('projects').stream()
    projects = []
    for project in projects_ref:
        project_data = project.to_dict()
        project_data['id'] = project.id
        projects.append(project_data)

    # --- UPDATE THE CONTEXT ---
    context = {
        'projects': projects,
        'is_candidate': is_candidate  # Pass the flag to the template
    }

    return render(request, 'projects/project_list.html', context)

# --- Dynamic View for a Single Project Challenge ---
def project_challenge_page(request, project_id):
    uid = request.session.get('firebase_uid')
    is_candidate = CandidateProfile.objects.filter(firebase_uid=uid).exists() if uid else False

    # --- NEW: Check if a submission already exists for the GET request ---
    submission_exists = False
    if is_candidate:
        # Check Firestore for an existing submission document
        existing_sub_query = firestore_db.collection('submissions').where('projectId', '==', project_id).where(
            'candidateId', '==', uid).limit(1).get()
        if existing_sub_query:
            submission_exists = True
    # -------------------------------------------------------------------

    if request.method == 'POST':
        if not is_candidate:
            messages.error(request, 'Only candidates are allowed to submit projects.')
            return redirect('project_challenge_page', project_id=project_id)

        # --- NEW LOGIC: Find and delete previous submissions ---
        existing_subs_stream = firestore_db.collection('submissions').where('projectId', '==', project_id).where(
            'candidateId', '==', uid).stream()
        for sub_doc in existing_subs_stream:
            old_submission_data = sub_doc.to_dict()
            old_file_path = old_submission_data.get('filePath')

            # Delete the old file from Firebase Storage
            if old_file_path:
                bucket.blob(old_file_path).delete()

            # Delete the old record from Firestore
            firestore_db.collection('submissions').document(sub_doc.id).delete()
        # ----------------------------------------------------

        # --- Proceed with the new upload (this logic is unchanged) ---
        uploaded_file = request.FILES['project_file']
        file_path = f"submissions/{project_id}/{uid}/{uploaded_file.name}"
        blob = bucket.blob(file_path)
        blob.upload_from_file(uploaded_file, content_type=uploaded_file.content_type)

        submission_id = str(uuid.uuid4())
        submission_data = {
            'projectId': project_id,
            'candidateId': uid,
            'fileName': uploaded_file.name,
            'filePath': file_path,
            'submittedAt': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'public_url': None
        }
        firestore_db.collection('submissions').document(submission_id).set(submission_data)

        messages.success(request, 'Your new submission was successful!')
        return redirect('project_challenge_page', project_id=project_id)

    project_ref = firestore_db.collection('projects').document(project_id).get()
    if not project_ref.exists:
        messages.error(request, 'Project not found.')
        return redirect('project_list')

    project = project_ref.to_dict()
    context = {
        'project': project,
        'is_candidate': is_candidate,
        'submission_exists': submission_exists  # Pass the flag to the template
    }
    return render(request, 'projects/project_challenge_page.html', context)



def view_submissions(request, project_id):
    # Security check for recruiters
    uid = request.session.get('firebase_uid')
    if not RecruiterProfile.objects.filter(firebase_uid=uid).exists():
        messages.error(request, "You don't have permission to view this page.")
        return redirect('project_list')

    # 1. Fetch all submission documents from Firestore
    subs_ref = firestore_db.collection('submissions').where('projectId', '==', project_id).stream()

    submissions = []
    candidate_uids = set()  # Use a set to store unique UIDs

    # First loop: gather submission data and unique candidate UIDs
    for sub in subs_ref:
        sub_data = sub.to_dict()
        sub_data['id'] = sub.id
        submissions.append(sub_data)
        if 'candidateId' in sub_data:
            candidate_uids.add(sub_data['candidateId'])

    # 2. Fetch all required candidate profiles from Django in a single, efficient query
    if candidate_uids:
        profiles = CandidateProfile.objects.filter(firebase_uid__in=list(candidate_uids))
        # Create a lookup dictionary for easy access: {uid: "First Last"}
        profiles_lookup = {p.firebase_uid: f"{p.first_name} {p.last_name}" for p in profiles}

        # 3. Second loop: add the candidate's name to each submission
        for sub in submissions:
            sub['candidate_name'] = profiles_lookup.get(sub.get('candidateId'), 'Unknown User')

    context = {
        'submissions': submissions,
        'project_id': project_id
    }
    return render(request, 'projects/view_submissions.html', context)


def download_submission(request, submission_id):
    # Security: Only allow recruiters to download
    uid = request.session.get('firebase_uid')
    if not RecruiterProfile.objects.filter(firebase_uid=uid).exists():
        return redirect('project_list')

    # Get the submission record from Firestore
    sub_ref = firestore_db.collection('submissions').document(submission_id).get()
    if not sub_ref.exists:
        return redirect('project_list') # Or show a 404

    file_path = sub_ref.to_dict().get('filePath')

    # Generate a secure, temporary download URL (valid for 15 minutes)
    blob = bucket.blob(file_path)
    download_url = blob.generate_signed_url(expiration=timedelta(minutes=15))

    # Redirect the recruiter's browser to the URL to start the download
    return redirect(download_url)

def download_all_submissions(request, project_id):
    # Security: Only allow recruiters to download
    uid = request.session.get('firebase_uid')
    if not RecruiterProfile.objects.filter(firebase_uid=uid).exists():
        messages.error(request, "You don't have permission to perform this action.")
        return redirect('project_list')

    # 1. Get all submission records for the project
    subs_ref = firestore_db.collection('submissions').where('projectId', '==', project_id).stream()

    # 2. Create an in-memory ZIP file
    in_memory_zip = io.BytesIO()
    with zipfile.ZipFile(in_memory_zip, 'w', zipfile.ZIP_DEFLATED) as zf:
        # 3. Download each file from Storage and add it to the ZIP
        for sub_doc in subs_ref:
            submission = sub_doc.to_dict()
            file_path = submission.get('filePath')
            file_name = submission.get('fileName')

            if file_path and file_name:
                blob = bucket.blob(file_path)
                file_bytes = blob.download_as_bytes()
                # Add the file to the zip with its original name
                zf.writestr(file_name, file_bytes)

    in_memory_zip.seek(0)

    # 4. Create an HTTP response to serve the ZIP file
    response = HttpResponse(in_memory_zip.read(), content_type='application/zip')
    response['Content-Disposition'] = f'attachment; filename="submissions_{project_id}.zip"'
    return response

def deploy_submission(request, submission_id):
    # 1. Security: Only allow recruiters to run this
    uid = request.session.get('firebase_uid')
    if not RecruiterProfile.objects.filter(firebase_uid=uid).exists():
        messages.error(request, "You don't have permission to perform this action.")
        return redirect('project_list')

    # 2. Get the submission record from Firestore
    sub_ref = firestore_db.collection('submissions').document(submission_id)
    submission = sub_ref.get().to_dict()

    # 3. Optimization: If already deployed, just redirect
    if submission.get('public_url'):
        return redirect(submission.get('public_url'))

    # 4. If not deployed, call the deployment service
    try:
        bucket_name = os.environ.get('FIREBASE_STORAGE_BUCKET')
        bucket_url = f"gs://{bucket_name}/{submission.get('filePath')}"

        deploy_service_url = "http://localhost:8088/deploy" # 100.85.184.38
        headers = {"Content-Type": "application/json"}
        payload = {"bucket_url": bucket_url}

        response = requests.post(deploy_service_url, json=payload, timeout=60)
        response.raise_for_status()

        deploy_data = response.json()
        public_url = deploy_data.get("public_url")

        if public_url:
            # 5. Save the new URL to Firestore and redirect
            sub_ref.update({'public_url': public_url})
            messages.success(request, f'Deployment successful at {public_url}! (May need 1 minute for DNS to propagate)')
            return redirect(public_url)
        else:
            messages.error(request, "Deployment succeeded but did not return a valid URL.")
            # Redirect back to the list of submissions for that project
            return redirect('view_submissions', project_id=submission.get('projectId'))

    except requests.exceptions.RequestException as e:
        messages.error(request, f"Deployment failed: {e}")
        return redirect('view_submissions', project_id=submission.get('projectId'))