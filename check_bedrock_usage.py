import boto3
from datetime import datetime, timedelta

def get_bedrock_usage():
    # Initialize the CloudWatch client
    client = boto3.client(
        'cloudwatch',
        aws_access_key_id='REDACTED_AWS_ACCESS_KEY',
        aws_secret_access_key='REDACTED_AWS_SECRET_GENERIC',
        region_name='us-east-1'
    )
    
    # We will look at the last 14 days
    end_time = datetime.utcnow()
    start_time = end_time - timedelta(days=14)
    
    # First, list all Bedrock metrics to find which models have been used
    try:
        metrics_response = client.list_metrics(
            Namespace='AWS/Bedrock',
            MetricName='InvocationCount'
        )
    except Exception as e:
        print(f"Failed to list metrics. Do you have CloudWatch permissions? Error: {e}")
        return

    models = set()
    for metric in metrics_response.get('Metrics', []):
        for dim in metric.get('Dimensions', []):
            if dim['Name'] == 'ModelId':
                models.add(dim['Value'])
                
    if not models:
        print("No Bedrock usage metrics found for the last 14 days.")
        return

    print("--- Bedrock Usage (Last 14 Days) ---")
    
    metrics_to_check = ['InvocationCount', 'InputTokenCount', 'OutputTokenCount']
    
    for model in models:
        print(f"\nModel: {model}")
        for metric_name in metrics_to_check:
            try:
                response = client.get_metric_statistics(
                    Namespace='AWS/Bedrock',
                    MetricName=metric_name,
                    Dimensions=[
                        {
                            'Name': 'ModelId',
                            'Value': model
                        }
                    ],
                    StartTime=start_time,
                    EndTime=end_time,
                    Period=14 * 24 * 60 * 60,  # Aggregate over the entire period
                    Statistics=['Sum']
                )
                
                datapoints = response.get('Datapoints', [])
                if datapoints:
                    total = datapoints[0].get('Sum', 0)
                    print(f"  {metric_name}: {int(total)}")
                else:
                    print(f"  {metric_name}: 0")
            except Exception as e:
                print(f"  {metric_name}: Error retrieving metric ({e})")

if __name__ == "__main__":
    get_bedrock_usage()
