from rest_framework import serializers



class ChatbotSerializer(serializers.Serializer):
    code = serializers.CharField(required=False, allow_blank=True)
    currentMsg = serializers.CharField()
    history = serializers.ListField(child=serializers.DictField(), required=False)


class VisSer(serializers.Serializer):
    code=serializers.CharField()
    input=serializers.CharField(required=False, allow_blank=True)


class HanSer(serializers.Serializer):
    userId=serializers.CharField()


class CFCoachMessageSerializer(serializers.Serializer):
    sender = serializers.ChoiceField(choices=["user", "bot"])
    content = serializers.CharField(max_length=1500)


class CFCoachSerializer(serializers.Serializer):
    userId = serializers.CharField(max_length=100)
    currentMsg = serializers.CharField(max_length=1000)
    history = CFCoachMessageSerializer(many=True, required=False, default=list)