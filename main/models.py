import re
import secrets
from datetime import date
from django.db import models
from django.contrib.auth.models import User


def normalize_phone(raw_phone: str) -> str:
    digits = re.sub(r"\D", "", raw_phone or "")
    if len(digits) == 9:
        digits = "998" + digits
    return f"+{digits}" if digits else ""


class TelegramUser(models.Model):
    telegram_id = models.BigIntegerField(unique=True)
    full_name = models.CharField(max_length=255)
    username = models.CharField(max_length=255, blank=True, null=True)
    phone_number = models.CharField(max_length=20, blank=True, null=True)

    def __str__(self):
        return f"{self.full_name} ({self.phone_number})"


class Filial(models.Model):
    owner_user = models.ForeignKey(
        User, on_delete=models.CASCADE, null=True, blank=True, related_name="owned_filials"
    )
    owner = models.ForeignKey(
        TelegramUser, on_delete=models.SET_NULL, null=True, blank=True, related_name="filials"
    )
    name = models.CharField(max_length=255, default="Asosiy filial")
    inn = models.CharField(max_length=20, blank=True, null=True)
    kelajak_token = models.TextField(blank=True, null=True)
    pair_code = models.CharField(max_length=16, unique=True, blank=True)
    telegram_chat_id = models.BigIntegerField(blank=True, null=True)
    last_synced_at = models.DateTimeField(blank=True, null=True)
    is_active = models.BooleanField(default=True)

    def save(self, *args, **kwargs):
        if not self.pair_code:
            raw = secrets.token_hex(4).upper()
            self.pair_code = f"{raw[:4]}-{raw[4:]}"
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} ({self.telegram_chat_id or self.pair_code})"


class StaffProfile(models.Model):
    ROLE_CHOICES = [
        ("owner", "Markaz egasi"),
        ("manager", "Menejer"),
        ("admin", "Administrator"),
        ("teacher", "O‘qituvchi"),
    ]
    LANG_CHOICES = [
        ("uz", "O'zbekcha"),
        ("ru", "Русский"),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="staff")
    phone = models.CharField(max_length=25, unique=True)
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default="admin")
    filial = models.ForeignKey(
        Filial, on_delete=models.SET_NULL, null=True, blank=True, related_name="staff_members"
    )
    teacher_match_name = models.CharField(max_length=255, blank=True, default="")
    language = models.CharField(max_length=5, choices=LANG_CHOICES, default="uz")

    @property
    def full_name(self):
        return self.user.first_name or self.phone

    @property
    def initials(self):
        parts = self.full_name.split()
        if len(parts) >= 2:
            return f"{parts[0][0]}{parts[1][0]}".upper()
        return self.full_name[:2].upper()

    def __str__(self):
        return f"{self.full_name} ({self.get_role_display()})"


class Course(models.Model):
    filial = models.ForeignKey(Filial, on_delete=models.CASCADE, related_name="courses")
    external_id = models.IntegerField(null=True, blank=True)
    name = models.CharField(max_length=255)
    category = models.CharField(max_length=255, blank=True, default="")
    monthly_price = models.FloatField(default=0.0)
    expires_at = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=64, default="Tasdiqlangan")

    class Meta:
        unique_together = ("filial", "name")

    @property
    def days_left(self):
        if not self.expires_at:
            return None
        return (self.expires_at - date.today()).days

    def __str__(self):
        return self.name


class StudentGroup(models.Model):
    filial = models.ForeignKey(Filial, on_delete=models.CASCADE, related_name="groups")
    external_id = models.IntegerField(null=True, blank=True)
    course = models.ForeignKey(Course, on_delete=models.SET_NULL, null=True, blank=True, related_name="groups")
    assigned_admin = models.ForeignKey(
        StaffProfile, on_delete=models.SET_NULL, null=True, blank=True, related_name="assigned_groups"
    )
    name = models.CharField(max_length=255)
    teacher_name = models.CharField(max_length=255, blank=True, default="")
    days = models.JSONField(default=list, blank=True)
    scheduled_at = models.CharField(max_length=16, blank=True, default="")
    finishes_at = models.CharField(max_length=16, blank=True, default="")
    is_active = models.BooleanField(default=True)

    class Meta:
        unique_together = ("filial", "name")

    @property
    def days_display(self):
        names = {1: "Du", 2: "Se", 3: "Chor", 4: "Pay", 5: "Ju", 6: "Sha", 7: "Yak"}
        return ", ".join(names.get(d, str(d)) for d in (self.days or []))

    @property
    def time_display(self):
        if self.scheduled_at and self.finishes_at:
            return f"{self.scheduled_at[:5]}–{self.finishes_at[:5]}"
        return self.scheduled_at[:5] if self.scheduled_at else "—"

    def __str__(self):
        return self.name


class Student(models.Model):
    filial = models.ForeignKey(Filial, on_delete=models.CASCADE, related_name="students")
    pinfl = models.CharField(max_length=32, db_index=True)
    full_name = models.CharField(max_length=255)
    birth_date = models.DateField(null=True, blank=True)
    school_name = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        unique_together = ("filial", "pinfl")

    @property
    def masked_pinfl(self):
        if len(self.pinfl) >= 14:
            return f"{self.pinfl[:4]}****{self.pinfl[-4:]}"
        return self.pinfl

    @property
    def age(self):
        if not self.birth_date:
            return None
        today = date.today()
        return today.year - self.birth_date.year - (
            (today.month, today.day) < (self.birth_date.month, self.birth_date.day)
        )

    def __str__(self):
        return self.full_name


class MonthlyAttendance(models.Model):
    filial = models.ForeignKey(Filial, on_delete=models.CASCADE, related_name="attendances")
    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name="attendances")
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name="attendances")
    group = models.ForeignKey(StudentGroup, on_delete=models.SET_NULL, null=True, blank=True, related_name="attendances")
    year = models.IntegerField()
    month = models.IntegerField()

    monthly_price = models.FloatField(default=0.0)
    present_count = models.IntegerField(default=0)
    absent_count = models.IntegerField(default=0)
    upcoming_count = models.IntegerField(default=0)
    uncounted_count = models.IntegerField(default=0)
    planned_count = models.IntegerField(default=0)

    current_subsidy = models.FloatField(default=0.0)
    forecast_subsidy = models.FloatField(default=0.0)
    lost_subsidy = models.FloatField(default=0.0)
    days_data = models.JSONField(default=list, blank=True)

    class Meta:
        unique_together = ("filial", "student", "course", "year", "month")

    @property
    def attendance_percent(self):
        completed = self.present_count + self.absent_count
        if completed == 0:
            return 0
        return round((self.present_count / completed) * 100)


class Application(models.Model):
    filial = models.ForeignKey(Filial, on_delete=models.CASCADE, related_name="applications")
    external_id = models.IntegerField(null=True, blank=True)
    student_name = models.CharField(max_length=255)
    pinfl = models.CharField(max_length=32, blank=True, default="")
    course_name = models.CharField(max_length=255, blank=True, default="")
    group_name = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(max_length=64, default="Jarayonda")
    created_date = models.CharField(max_length=32, blank=True, default="")


class NotificationLog(models.Model):
    filial = models.ForeignKey(Filial, on_delete=models.CASCADE)
    group_id = models.IntegerField()
    lesson_date = models.DateField()
    event_type = models.CharField(max_length=16, default="start")
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("filial", "group_id", "lesson_date", "event_type")


class GroupSchedule(models.Model):
    filial = models.ForeignKey(Filial, on_delete=models.CASCADE, related_name="group_schedules")
    group_id = models.IntegerField(null=True, blank=True)
    group_name = models.CharField(max_length=150)
    face_id_start = models.TimeField()
    face_id_end = models.TimeField()
    is_active = models.BooleanField(default=True)

    class Meta:
        unique_together = ("filial", "group_name")

    def __str__(self):
        return f"{self.group_name} ({self.face_id_start:%H:%M} - {self.face_id_end:%H:%M})"