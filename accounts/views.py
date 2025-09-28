from django.shortcuts import render, redirect
from django.contrib import messages
from .models import CandidateProfile, RecruiterProfile
from firebase.firebase_config import auth_client, firestore_db


def register(request):
    if request.method == 'POST':
        email = request.POST.get('email')
        password = request.POST.get('password')
        profile_type = request.POST.get('profile_type')  # 'candidate' or 'recruiter'
        first_name = request.POST.get('first_name')
        last_name = request.POST.get('last_name')

        try:
            # 1. Create user in Firebase
            user = auth_client.create_user_with_email_and_password(email, password)
            firebase_uid = user['localId']

            # 2. Create profile in Django based on type
            if profile_type == 'candidate':
                CandidateProfile.objects.create(
                    firebase_uid=firebase_uid,
                    first_name=first_name,
                    last_name=last_name
                )
            elif profile_type == 'recruiter':
                RecruiterProfile.objects.create(
                    firebase_uid=firebase_uid,
                    first_name=first_name,
                    last_name=last_name,
                    company_name=request.POST.get('company_name', '')  # Example field
                )

            messages.success(request, 'Account created successfully! Please sign in.')
            return redirect('signin')

        except Exception as e:
            messages.error(request, f'Failed to register: {e}')
            return redirect('register')

    return render(request, 'accounts/register.html')


def signin(request):
    if request.method == 'POST':
        email = request.POST.get('email')
        password = request.POST.get('password')
        try:
            # 1. Sign user in with Firebase
            user = auth_client.sign_in_with_email_and_password(email, password)

            # 2. Store user info in session
            request.session['firebase_uid'] = user['localId']
            request.session['id_token'] = user['idToken']

            # 3. Redirect to the correct homepage
            uid = user['localId']
            if CandidateProfile.objects.filter(firebase_uid=uid).exists():
                return redirect('candidate_home')
            elif RecruiterProfile.objects.filter(firebase_uid=uid).exists():
                return redirect('recruiter_home')
            else:
                # Handle case where user exists in Firebase but not in Django DB
                messages.error(request, 'Profile not found.')
                return redirect('signin')

        except Exception as e:
            messages.error(request, f'Invalid credentials: {e}')
            return redirect('signin')

    return render(request, 'accounts/signin.html')


def password_reset(request):
    if request.method == 'POST':
        email = request.POST.get('email')
        try:
            auth_client.send_password_reset_email(email)
            messages.success(request, 'Password reset email sent!')
            return redirect('signin')
        except Exception as e:
            messages.error(request, f'Error: {e}')

    return render(request, 'accounts/password_reset.html')


def signout(request):
    # Clear the session
    request.session.flush()
    messages.success(request, 'You have been signed out.')
    return redirect('signin')


# --- Home Pages ---
def candidate_home(request):
    if 'firebase_uid' not in request.session:
        return redirect('signin')  # Protect the route

    uid = request.session.get('firebase_uid')
    profile = CandidateProfile.objects.get(firebase_uid=uid)
    return render(request, 'accounts/candidate_home.html', {'profile': profile})


def recruiter_home(request):
    if 'firebase_uid' not in request.session:
        return redirect('signin')  # Protect the route

    uid = request.session.get('firebase_uid')
    profile = RecruiterProfile.objects.get(firebase_uid=uid)

    projects_ref = firestore_db.collection('projects').where('recruiter_uid', '==', uid).stream()
    projects = []
    for project in projects_ref:
        project_data = project.to_dict()
        project_data['id'] = project.id
        projects.append(project_data)

    context = {
        'profile': profile,
        'projects': projects  # Pass the projects to the template
    }
    return render(request, 'accounts/recruiter_home.html', context)

def dashboard_redirect(request):
    """
    Redirects logged-in users to their appropriate dashboard.
    """
    uid = request.session.get('firebase_uid')
    if uid:
        if CandidateProfile.objects.filter(firebase_uid=uid).exists():
            return redirect('candidate_home')
        elif RecruiterProfile.objects.filter(firebase_uid=uid).exists():
            return redirect('recruiter_home')

    # If no profile is found or user is not logged in, go to landing page
    return redirect('landing_page')