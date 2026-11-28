import * as path from 'path';
import {CfnResource, CfnOutput, CfnParameter, Duration, RemovalPolicy, Stack, StackProps} from 'aws-cdk-lib';
import {Construct} from 'constructs';
import * as ecs from 'aws-cdk-lib/aws-ecs';
import * as cognito from 'aws-cdk-lib/aws-cognito';
import * as db from 'aws-cdk-lib/aws-dynamodb';
import * as ecr from 'aws-cdk-lib/aws-ecr-assets';
import * as iam from 'aws-cdk-lib/aws-iam';


export class InfrastructureStack extends Stack {
  constructor(scope:Construct,id:string,props?:StackProps) {
    super(scope,id,props);
    const consoleOrigin=new CfnParameter(this,'ConsoleOrigin',{type:'String',allowedPattern:'https://[A-Za-z0-9.-]+',description:'Vercel or custom HTTPS console origin without trailing slash'});
    const domainPrefix=new CfnParameter(this,'LoginDomainPrefix',{type:'String',allowedPattern:'[a-z0-9-]+',description:'Unique Cognito hosted sign-in domain prefix'});
    const endpoint=new CfnParameter(this,'DispatchEndpoint',{type:'String',allowedPattern:'https://.+'});
    const secret=new CfnParameter(this,'DispatchSecretArn',{type:'String',description:'Existing Secrets Manager ARN holding the raw HMAC secret'});
    const table=new db.Table(this,'RescueRecordsV2',{
      partitionKey:{name:'PK',type:db.AttributeType.STRING},sortKey:{name:'SK',type:db.AttributeType.STRING},
      billingMode:db.BillingMode.PAY_PER_REQUEST,timeToLiveAttribute:'expiry',deletionProtection:true,
      pointInTimeRecoverySpecification:{pointInTimeRecoveryEnabled:true},removalPolicy:RemovalPolicy.RETAIN
    });
    const pool=new cognito.UserPool(this,'PilotUsers',{selfSignUpEnabled:false,signInAliases:{email:true},
      removalPolicy:RemovalPolicy.RETAIN});
    for(const groupName of ['operator','vendor','rider','ngo']){
      new cognito.CfnUserPoolGroup(this,groupName,{userPoolId:pool.userPoolId,groupName});
    }
    const domain=pool.addDomain('Login',{cognitoDomain:{domainPrefix:domainPrefix.valueAsString}});
    const client=pool.addClient('Console',{authFlows:{userSrp:true},generateSecret:false,
      oAuth:{flows:{authorizationCodeGrant:true},scopes:[cognito.OAuthScope.OPENID],callbackUrls:[consoleOrigin.valueAsString+'/']},
      accessTokenValidity:Duration.minutes(30),preventUserExistenceErrors:true});
    const image=new ecr.DockerImageAsset(this,'RescueImage',{directory:path.resolve(__dirname,'../..'),
      file:'backend/Dockerfile',exclude:['**/node_modules','**/.git','**/cdk.out','**/dist','**/var','**/__pycache__']});
    const task=new iam.Role(this,'ApiTask',{assumedBy:new iam.ServicePrincipal('ecs-tasks.amazonaws.com')});
    table.grantReadWriteData(task);
    const execution=new iam.Role(this,'TaskExecution',{assumedBy:new iam.ServicePrincipal('ecs-tasks.amazonaws.com'),
      managedPolicies:[iam.ManagedPolicy.fromAwsManagedPolicyName('service-role/AmazonECSTaskExecutionRolePolicy')]});
    execution.addToPolicy(new iam.PolicyStatement({actions:['secretsmanager:GetSecretValue'],resources:[secret.valueAsString]}));
    image.repository.grantPull(execution);
    const infrastructure=new iam.Role(this,'ExpressInfrastructure',{assumedBy:new iam.ServicePrincipal('ecs.amazonaws.com'),
      managedPolicies:[iam.ManagedPolicy.fromAwsManagedPolicyName('service-role/AmazonECSInfrastructureRoleforExpressGatewayServices')]});
    const cluster=new ecs.CfnCluster(this,'PilotCluster',{});
    const env={RESCUE_STORE:'dynamodb',APP_MODE:'operations',DYNAMODB_TABLE_NAME:table.tableName,
      COGNITO_ISSUER:pool.userPoolProviderUrl,COGNITO_CLIENT_ID:client.userPoolClientId,DISPATCH_URL:endpoint.valueAsString,
      WEB_ORIGINS:consoleOrigin.valueAsString,COGNITO_DOMAIN:domain.baseUrl(),CONSOLE_ORIGIN:consoleOrigin.valueAsString};
    const service=new CfnResource(this,'RescueApi',{type:'AWS::ECS::ExpressGatewayService',properties:{
      Cluster:cluster.attrArn,ExecutionRoleArn:execution.roleArn,InfrastructureRoleArn:infrastructure.roleArn,
      TaskRoleArn:task.roleArn,HealthCheckPath:'/ready',Cpu:'256',Memory:'512',
      PrimaryContainer:{Image:image.imageUri,ContainerPort:8000,Environment:Object.entries(env).map(([Name,Value])=>({Name,Value})),
        Secrets:[{Name:'DISPATCH_SECRET',ValueFrom:secret.valueAsString}]}
    }});
    new CfnOutput(this,'ApiEndpoint',{value:service.getAtt('Endpoint').toString()});
    new CfnOutput(this,'ClientId',{value:client.userPoolClientId});
    new CfnOutput(this,'PoolId',{value:pool.userPoolId});
  }
}
