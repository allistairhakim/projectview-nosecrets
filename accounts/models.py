from django.db import models

class BaseProfile(models.Model):
    # This UID will link the Django profile to the Firebase user
    firebase_uid = models.CharField(max_length=255, unique=True, primary_key=True)
    first_name = models.CharField(max_length=100)
    last_name = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.first_name} {self.last_name}"

    class Meta:
        abstract = True # This makes it a base model, not a table in the DB

class CandidateProfile(BaseProfile):
    # Add candidate-specific fields here
    resume = models.FileField(upload_to='resumes/', blank=True, null=True)
    skills = models.TextField(blank=True)

class RecruiterProfile(BaseProfile):
    # Add recruiter-specific fields here
    company_name = models.CharField(max_length=200)
    job_title = models.CharField(max_length=100)