import {App} from 'aws-cdk-lib';
import {Template,Match} from 'aws-cdk-lib/assertions';
import {InfrastructureStack} from '../lib/infrastructure-stack';
test('durable operations store, scoped identity, health check',()=>{
  const t=Template.fromStack(new InfrastructureStack(new App(),'Test'));
  t.hasResourceProperties('AWS::DynamoDB::Table',{DeletionProtectionEnabled:true,PointInTimeRecoverySpecification:{PointInTimeRecoveryEnabled:true}});
  t.resourceCountIs('AWS::Cognito::UserPoolGroup',4);
  t.hasResourceProperties('AWS::ECS::ExpressGatewayService',{HealthCheckPath:'/ready'});
});
