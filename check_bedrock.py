import boto3

# Initialize the Bedrock administrative client
client = boto3.client(
    'bedrock',
    aws_access_key_id='REDACTED_AWS_ACCESS_KEY',
    aws_secret_access_key='REDACTED_AWS_SECRET_GENERIC',
    region_name='us-east-1'  # Change to your specific region
)

try:
    # Fetch the current invocation logging configuration
    response = client.get_model_invocation_logging_configuration()
    
    # Check if configuration exists and logging is enabled
    config = response.get('loggingConfig')
    if config and (config.get('textDataDeliveryEnabled') or config.get('imageDataDeliveryEnabled') or config.get('embeddingDataDeliveryEnabled')):
        print("Logging Status: ON")
    else:
        print("Logging Status: OFF")
except client.exceptions.ResourceNotFoundException:
    print("Logging Status: OFF (No configuration found)")
except Exception as e:
    print(f"Error checking status: {e}")
