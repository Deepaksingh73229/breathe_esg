"""
Organization Serializers.
"""
from rest_framework import serializers
from apps.organizations.models import Organization, UserOrganization
from django.contrib.auth import get_user_model

User = get_user_model()


class OrganizationSerializer(serializers.ModelSerializer):
    """Serializer for Organization CRUD."""
    class Meta:
        model = Organization
        fields = [
            "id", "name", "slug", "egrid_subregion", "country",
            "is_active", "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]


class OrganizationDetailSerializer(serializers.ModelSerializer):
    """Serializer with membership count."""
    member_count = serializers.IntegerField(source="user_memberships.count", read_only=True)
    facility_count = serializers.IntegerField(source="facilities_set.count", read_only=True)

    class Meta:
        model = Organization
        fields = [
            "id", "name", "slug", "egrid_subregion", "country",
            "is_active", "member_count", "facility_count",
            "created_at", "updated_at",
        ]


class UserOrganizationSerializer(serializers.ModelSerializer):
    """Serializer for organization memberships."""
    user_email = serializers.EmailField(source="user.email", read_only=True)
    user_name = serializers.SerializerMethodField()
    organization_name = serializers.CharField(source="organization.name", read_only=True)
    role_display = serializers.CharField(source="get_role_display", read_only=True)

    class Meta:
        model = UserOrganization
        fields = [
            "id", "user", "user_email", "user_name", "organization", "organization_name",
            "role", "role_display", "invited_by", "created_at",
        ]

    def get_user_name(self, obj):
        if obj.user:
            return f"{obj.user.first_name} {obj.user.last_name}".strip() or obj.user.email
        return ""
