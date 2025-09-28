from django.urls import path
from . import views

urlpatterns = [
    path('create/', views.create_project, name='create_project'),
    path('', views.project_list, name='project_list'), # The list is now at the root of /projects/
    path('<str:project_id>/', views.project_challenge_page, name='project_challenge_page'),
    path('<str:project_id>/submissions/', views.view_submissions, name='view_submissions'),
    path('submissions/<str:submission_id>/download/', views.download_submission, name='download_submission'),
    path('<str:project_id>/download-all/', views.download_all_submissions, name='download_all_submissions'),
    path('submissions/<str:submission_id>/deploy/', views.deploy_submission, name='deploy_submission'),
]