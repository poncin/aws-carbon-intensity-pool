# Pooled coefficients, AWS carbon model v3.0.1

1 contributors: poncin.

Intensities are for an average contributor in an average Region, location-based method, all scopes. Spread is the typical difference between companies.

| Service | Companies | kgCO2e per $1,000 list price | Spread between companies |
| --- | --- | --- | --- |
| AmazonBedrock/other-regions | 1 | 38660.17 | ±16% |
| AmazonBedrock/eu-west-1 | 1 | 33846.66 | ±16% |
| AmazonBedrock/eu-central-1 | 1 | 1435.61 | ±16% |
| AmazonDynamoDB | 1 | 564.45 | ±16% |
| AmazonAthena | 1 | 501.31 | ±16% |
| AWSLambda | 1 | 364.44 | ±16% |
| AmazonS3:instant-archive | 1 | 341.03 | ±16% |
| AmazonRedshift | 1 | 286.54 | ±16% |
| AmazonECS | 1 | 213.41 | ±16% |
| AmazonES | 1 | 171.28 | ±16% |
| AmazonEFS | 1 | 168.78 | ±16% |
| AmazonS3:infrequent | 1 | 162.11 | ±16% |
| AmazonRoute53 | 1 | 152.85 | ±16% |
| AWSCloudTrail | 1 | 130.02 | ±16% |
| AmazonVPC | 1 | 129.12 | ±16% |
| AmazonRDS | 1 | 94.09 | ±16% |
| AmazonFSx | 1 | 88.86 | ±16% |
| AmazonAppStream | 1 | 88.69 | ±16% |
| AmazonEC2:compute-storage-xen | 1 | 87.38 | ±16% |
| AmazonEC2:accelerated | 1 | 84.27 | ±16% |
| AmazonSageMaker | 1 | 84.01 | ±16% |
| AmazonEC2:compute-storage | 1 | 78.95 | ±16% |
| AWSGlue | 1 | 78.93 | ±16% |
| AmazonCloudWatch | 1 | 69.18 | ±16% |
| AmazonEC2:compute-r | 1 | 66.07 | ±16% |
| AmazonEC2:compute-c | 1 | 63.55 | ±16% |
| AmazonS3:storage | 1 | 60.94 | ±16% |
| AmazonEC2:highmem | 1 | 56.42 | ±16% |
| AmazonS3:archive | 1 | 56.14 | ±16% |
| AmazonEC2:compute-graviton | 1 | 49.96 | ±16% |
| AmazonEC2:compute | 1 | 49.72 | ±16% |
| AmazonEC2:snapshot@Other | 1 | 43.45 | ±16% |
| AmazonCloudFront | 1 | 42.26 | ±16% |
| AmazonGuardDuty | 1 | 39.34 | ±16% |
| AmazonElastiCache | 1 | 28.90 | ±16% |
| AmazonEC2:ebs@Other | 1 | 24.00 | ±16% |
| AmazonEC2:compute-burst | 1 | 20.71 | ±16% |
| AmazonEC2:compute-xen | 1 | 13.77 | ±16% |
| AmazonEC2:ebs | 1 | 11.28 | ±16% |
| AmazonQuickSight | 1 | 5.24 | ±16% |
| awswaf | 1 | 2.54 | ±16% |

## Region multipliers, scope1_3_lbm

| Region | Companies | Multiplier | 90% range |
| --- | --- | --- | --- |
| sa-east-1@Other | 1 | 0.19 | 0.09 to 0.41 |
| eu-south-2 | 1 | 0.29 | 0.07 to 1.26 |
| eu-north-1@Other | 1 | 0.35 | 0.23 to 0.54 |
| ca-central-1@Other | 1 | 0.44 | 0.34 to 0.56 |
| sa-east-1 | 1 | 0.45 | 0.34 to 0.60 |
| us-east-1@Other | 1 | 0.48 | 0.36 to 0.64 |
| us-west-2@Other | 1 | 0.49 | 0.36 to 0.67 |
| us-west-2 | 1 | 0.50 | 0.41 to 0.60 |
| ap-northeast-1@Other | 1 | 0.55 | 0.42 to 0.73 |
| eu-west-1@Other | 1 | 0.60 | 0.51 to 0.70 |
| eu-central-1@Other | 1 | 0.72 | 0.61 to 0.85 |
| us-east-1 | 1 | 0.75 | 0.69 to 0.81 |
| eu-west-3@Other | 1 | 0.76 | 0.64 to 0.92 |
| us-west-1@Other | 1 | 0.78 | 0.62 to 0.98 |
| ap-southeast-2 | 1 | 0.78 | 0.37 to 1.67 |
| us-east-2 | 1 | 0.86 | 0.73 to 1.02 |
| ca-central-1 | 1 | 0.90 | 0.56 to 1.44 |
| ap-southeast-1@Other | 1 | 0.90 | 0.76 to 1.07 |
| eu-west-2@Other | 1 | 0.93 | 0.66 to 1.29 |
| eu-central-1 | 1 | 0.95 | 0.85 to 1.07 |
| eu-west-3 | 1 | 1.00 | 0.79 to 1.25 |
| eu-west-1 | 1 | 1.01 | 0.96 to 1.07 |
| eu-north-1 | 1 | 1.03 | 0.39 to 2.73 |
| us-west-1 | 1 | 1.08 | 0.59 to 2.00 |
| eu-west-2 | 1 | 1.10 | 0.91 to 1.32 |
| eu-central-2@Other | 1 | 1.11 | 0.88 to 1.40 |
| ap-northeast-2 | 1 | 1.13 | 0.32 to 4.01 |
| us-east-2@Other | 1 | 1.15 | 0.80 to 1.65 |
| ap-southeast-1 | 1 | 1.19 | 1.00 to 1.41 |
| ap-southeast-2@Other | 1 | 1.30 | 1.06 to 1.58 |
| ap-northeast-2@Other | 1 | 1.34 | 1.02 to 1.76 |
| af-south-1 | 1 | 1.37 | 1.10 to 1.71 |
| eu-south-2@Other | 1 | 1.58 | 0.55 to 4.52 |
| ap-northeast-3 | 1 | 1.68 | 0.38 to 7.41 |
| ap-northeast-1 | 1 | 1.79 | 0.42 to 7.60 |
| me-central-1@Other | 1 | 2.26 | 1.77 to 2.90 |
| ap-south-1 | 1 | 2.35 | 1.62 to 3.41 |
| ap-northeast-3@Other | 1 | 2.58 | 1.83 to 3.64 |
| ap-east-1@Other | 1 | 2.71 | 2.13 to 3.46 |
| eu-south-1@Other | 1 | 2.86 | 2.21 to 3.70 |
| me-south-1 | 1 | 3.71 | 1.62 to 8.53 |
| ap-south-1@Other | 1 | 3.77 | 2.96 to 4.81 |
| il-central-1@Other | 1 | 4.33 | 3.38 to 5.55 |
| ap-southeast-3@Other | 1 | 5.21 | 4.08 to 6.65 |
| af-south-1@Other | 1 | 5.77 | 3.64 to 9.15 |
| ap-south-2@Other | 1 | 8.07 | 6.05 to 10.77 |
| ap-southeast-4@Other | 1 | 9.36 | 7.26 to 12.05 |
| me-south-1@Other | 1 | 12.06 | 9.39 to 15.49 |

## Region multipliers, scope2_lbm

| Region | Companies | Multiplier | 90% range |
| --- | --- | --- | --- |
| ca-central-1@Other | 1 | 0.01 | 0.00 to 0.01 |
| ca-central-1 | 1 | 0.01 | 0.01 to 0.01 |
| eu-north-1 | 1 | 0.05 | 0.02 to 0.18 |
| sa-east-1@Other | 1 | 0.08 | 0.04 to 0.16 |
| sa-east-1 | 1 | 0.18 | 0.14 to 0.24 |
| eu-south-2 | 1 | 0.24 | 0.06 to 1.03 |
| eu-west-3@Other | 1 | 0.32 | 0.25 to 0.40 |
| eu-west-3 | 1 | 0.44 | 0.37 to 0.53 |
| us-west-2@Other | 1 | 0.49 | 0.36 to 0.68 |
| us-east-1@Other | 1 | 0.51 | 0.37 to 0.71 |
| us-west-1@Other | 1 | 0.53 | 0.39 to 0.71 |
| eu-west-1@Other | 1 | 0.55 | 0.45 to 0.66 |
| us-west-2 | 1 | 0.60 | 0.49 to 0.73 |
| eu-west-2@Other | 1 | 0.61 | 0.41 to 0.91 |
| ap-northeast-1@Other | 1 | 0.64 | 0.50 to 0.82 |
| eu-central-2@Other | 1 | 0.69 | 0.57 to 0.85 |
| eu-central-1@Other | 1 | 0.70 | 0.57 to 0.85 |
| eu-south-2@Other | 1 | 0.71 | 0.27 to 1.84 |
| us-west-1 | 1 | 0.74 | 0.33 to 1.69 |
| eu-west-2 | 1 | 0.80 | 0.65 to 0.99 |
| us-east-1 | 1 | 0.90 | 0.83 to 0.98 |
| eu-west-1 | 1 | 1.04 | 0.98 to 1.10 |
| eu-central-1 | 1 | 1.06 | 0.95 to 1.18 |
| us-east-2 | 1 | 1.16 | 0.99 to 1.37 |
| ap-southeast-1@Other | 1 | 1.18 | 0.96 to 1.44 |
| us-east-2@Other | 1 | 1.33 | 0.80 to 2.21 |
| ap-northeast-2@Other | 1 | 1.70 | 1.35 to 2.15 |
| ap-southeast-1 | 1 | 1.70 | 1.45 to 2.00 |
| ap-southeast-2@Other | 1 | 1.84 | 1.39 to 2.43 |
| ap-northeast-2 | 1 | 1.89 | 0.55 to 6.42 |
| ap-southeast-2 | 1 | 2.00 | 1.55 to 2.58 |
| ap-northeast-3 | 1 | 2.06 | 0.61 to 6.89 |
| me-central-1@Other | 1 | 2.12 | 1.73 to 2.60 |
| af-south-1 | 1 | 2.37 | 1.94 to 2.90 |
| eu-south-1@Other | 1 | 2.65 | 2.12 to 3.32 |
| ap-northeast-1 | 1 | 2.83 | 0.66 to 12.15 |
| ap-northeast-3@Other | 1 | 3.09 | 2.27 to 4.22 |
| ap-south-1 | 1 | 3.24 | 2.48 to 4.22 |
| ap-south-1@Other | 1 | 4.17 | 3.21 to 5.42 |
| ap-east-1@Other | 1 | 4.22 | 3.42 to 5.21 |
| il-central-1@Other | 1 | 4.30 | 3.46 to 5.35 |
| me-south-1 | 1 | 5.59 | 2.15 to 14.57 |
| ap-southeast-3@Other | 1 | 7.02 | 5.66 to 8.72 |
| af-south-1@Other | 1 | 7.23 | 4.23 to 12.34 |
| ap-south-2@Other | 1 | 7.77 | 5.98 to 10.09 |
| ap-southeast-4@Other | 1 | 13.43 | 10.82 to 16.66 |
| me-south-1@Other | 1 | 17.50 | 14.11 to 21.70 |
