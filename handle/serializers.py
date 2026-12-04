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