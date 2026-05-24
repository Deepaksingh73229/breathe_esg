"""
Organization API Views.
"""
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from django_filters.rest_framework import DjangoFilterBackend

from apps.organizations.models import Organization, UserOrganization
from .serializers import OrganizationSerializer, OrganizationDetailSerializer, UserOrganizationSerializer


class OrganizationViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing organizations.

    Users can only see organizations they belong to.
    Admins can create new organizations.
    """
    queryset = Organization.objects.filter(is_active=True, is_deleted=False)
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ["country", "is_active"]

    def get_serializer_class(self):
        if self.action in ["retrieve", "list"]:
            return OrganizationDetailSerializer
        return OrganizationSerializer

    def get_queryset(self):
        """Scope to user's organizations."""
        user_orgs = self.request.user.organization_memberships.values_list("organization_id", flat=True)
        return Organization.objects.filter(id__in=user_orgs, is_active=True, is_deleted=False)

    def perform_create(self, serializer):
        """Create org and add creator as admin."""
        org = serializer.save(created_by=self.request.user)
        UserOrganization.objects.create(
            user=self.request.user,
            organization=org,
            role="admin",
            invited_by=self.request.user,
            created_by=self.request.user,
        )
        return org

    @action(detail=True, methods=["get", "post"])
    def members(self, request, pk=None):
        """Get or add organization members."""
        org = self.get_object()

        if request.method == "GET":
            members = UserOrganization.objects.filter(organization=org, is_deleted=False)
            serializer = UserOrganizationSerializer(members, many=True)
            return Response(serializer.data)

        # POST: add member
        serializer = UserOrganizationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(organization=org, invited_by=request.user, created_by=request.user)
        return Response(serializer.data, status=status.HTTP_201_CREATED)
