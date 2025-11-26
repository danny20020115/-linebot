from django.contrib import admin
from django.http import HttpResponse
from django.urls import path, re_path
from testapp.views import callback

def home(_request):
    return HttpResponse("LINE Bot is running!")

urlpatterns = [
    # 接受 /callback 與 /callback/（避免尾巴 / 的差異）
    re_path(r"^callback/?$", callback),
    path("admin/", admin.site.urls),
    path("", home),
]
