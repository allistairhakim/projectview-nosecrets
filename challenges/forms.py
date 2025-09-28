from django import forms

class ProjectChallengeForm(forms.Form):
    title = forms.CharField(label="Project Title", max_length=100, widget=forms.TextInput(attrs={'class': 'form-control'}))
    description = forms.CharField(label="Project Description", widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 5}))
    deadline = forms.DateField(label="Submission Deadline", widget=forms.DateInput(attrs={'class': 'form-control', 'type': 'date'}))