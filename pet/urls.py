from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path('admin/', admin.site.urls),
    path('', include('pethostel.urls')),
    path('api/', include('pethostel.api_urls')),
]
