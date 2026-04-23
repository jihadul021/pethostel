from rest_framework.routers import DefaultRouter

from .api_views import BookingViewSet, PetViewSet, RoomViewSet

router = DefaultRouter()
router.register(r'pets', PetViewSet, basename='pet')
router.register(r'bookings', BookingViewSet, basename='booking')
router.register(r'rooms', RoomViewSet, basename='room')

urlpatterns = router.urls
