from django.urls import path
from . import views

urlpatterns = [
    path('register/', views.register, name='register'),
    path('signin/', views.signin, name='signin'),
    path('signout/', views.signout, name='signout'),
    path('password-reset/', views.password_reset, name='password_reset'),
    path('candidate/home/', views.candidate_home, name='candidate_home'),
    path('recruiter/home/', views.recruiter_home, name='recruiter_home'),
    path('dashboard/', views.dashboard_redirect, name='dashboard_redirect'),
]