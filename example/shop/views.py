import os
import sys
import time

from django.conf import settings
from django.http import HttpResponse
from django.shortcuts import render
from rest_framework.decorators import api_view
from rest_framework.response import Response

MESSAGE = "v1"


def message(request):
    return HttpResponse(MESSAGE)


def pid(request):
    return HttpResponse(str(os.getpid()))


def argv(request):
    return HttpResponse(" ".join(sys.argv))


def slow(request):
    time.sleep(float(request.GET.get("s", "0.5")))
    return HttpResponse(MESSAGE)


def page(request):
    return render(request, "page.html")


def greeting(request):
    return HttpResponse(settings.GREETING)


@api_view(["GET"])
def drf(request):
    return Response({"ok": True})
