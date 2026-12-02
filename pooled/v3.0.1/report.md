# Pooled coefficients, AWS carbon model v3.0.1

1 contributors: poncin.

Intensities are for an average contributor in an average Region, location-based method, all scopes. Spread is the typical difference between companies.

| Service | Companies | kgCO2e per $1,000 list price | Spread between companies |
| --- | --- | --- | --- |
| AmazonBedrock/other-regions | 1 | 60686.32 | ±16% |
| AmazonBedrock/eu-west-1 | 1 | 32598.10 | ±16% |
| AmazonBedrock/eu-central-1 | 1 | 1506.47 | ±16% |
| AmazonDynamoDB | 1 | 458.62 | ±16% |
| AWSCertificateManager | 1 | 430.31 | ±16% |
| AmazonAthena | 1 | 406.18 | ±16% |
| AWSLambda | 1 | 334.83 | ±16% |
| AmazonS3:instant-archive | 1 | 325.47 | ±16% |
| AmazonRedshift | 1 | 241.65 | ±16% |
| AmazonSageMaker | 1 | 209.48 | ±16% |
| AWSCloudTrail | 1 | 197.62 | ±16% |
| AmazonECS | 1 | 183.27 | ±16% |
| AmazonS3:infrequent | 1 | 169.44 | ±16% |
| AmazonEFS | 1 | 148.22 | ±16% |
| AmazonES | 1 | 139.87 | ±16% |
| AmazonVPC | 1 | 130.74 | ±16% |
| AmazonEC2:accelerated | 1 | 101.93 | ±16% |
| AmazonElastiCache | 1 | 98.74 | ±16% |
| AmazonS3:archive | 1 | 95.53 | ±16% |
| AmazonEC2:compute-storage-xen | 1 | 88.14 | ±16% |
| AmazonRoute53 | 1 | 81.65 | ±16% |
| AmazonFSx | 1 | 75.22 | ±16% |
| AmazonAppStream | 1 | 74.67 | ±16% |
| AmazonEC2:compute-c | 1 | 68.50 | ±16% |
| AmazonRDS | 1 | 68.24 | ±16% |
| AmazonEC2:compute-r | 1 | 67.02 | ±16% |
| AmazonS3:storage | 1 | 57.35 | ±16% |
| AmazonEC2:other-instances | 1 | 56.35 | ±16% |
| AWSGlue | 1 | 55.86 | ±16% |
| AmazonEC2:highmem | 1 | 55.10 | ±16% |
| AmazonEC2:compute | 1 | 48.60 | ±16% |
| AmazonEC2:compute-graviton | 1 | 47.14 | ±16% |
| AmazonEC2:compute-storage | 1 | 43.02 | ±16% |
| AmazonCloudFront | 1 | 29.66 | ±16% |
| AmazonCloudWatch | 1 | 25.85 | ±16% |
| AmazonQuickSight | 1 | 22.66 | ±16% |
| AmazonEC2:ebs@Other | 1 | 16.34 | ±16% |
| AmazonEC2:compute-pg | 1 | 15.41 | ±16% |
| AmazonEC2:ebs | 1 | 10.08 | ±16% |
| AmazonEC2:xen | 1 | 8.78 | ±16% |
| AmazonEC2:snapshot@Other | 1 | 6.82 | ±16% |

## Region multipliers, scope1_3_lbm

| Region | Companies | Multiplier | 90% range |
| --- | --- | --- | --- |
| sa-east-1@Other | 1 | 0.31 | 0.15 to 0.61 |
| ap-northeast-1@Other | 1 | 0.35 | 0.11 to 1.09 |
| eu-north-1@Other | 1 | 0.42 | 0.17 to 1.06 |
| us-west-2 | 1 | 0.49 | 0.38 to 0.63 |
| us-east-1@Other | 1 | 0.50 | 0.33 to 0.76 |
| us-west-2@Other | 1 | 0.52 | 0.34 to 0.78 |
| ca-central-1@Other | 1 | 0.55 | 0.23 to 1.29 |
| ap-southeast-2 | 1 | 0.58 | 0.27 to 1.27 |
| eu-central-2@Other | 1 | 0.64 | 0.23 to 1.77 |
| eu-west-1@Other | 1 | 0.73 | 0.56 to 0.95 |
| us-east-1 | 1 | 0.74 | 0.65 to 0.84 |
| us-east-2 | 1 | 0.85 | 0.67 to 1.08 |
| eu-central-1 | 1 | 0.89 | 0.79 to 1.01 |
| eu-west-3@Other | 1 | 0.90 | 0.68 to 1.19 |
| ap-northeast-2@Other | 1 | 0.92 | 0.31 to 2.69 |
| eu-central-1@Other | 1 | 0.97 | 0.73 to 1.29 |
| eu-west-3 | 1 | 1.00 | 0.67 to 1.49 |
| us-west-1@Other | 1 | 1.01 | 0.34 to 2.97 |
| eu-west-2 | 1 | 1.02 | 0.83 to 1.26 |
| eu-west-1 | 1 | 1.03 | 0.97 to 1.09 |
| ap-southeast-1@Other | 1 | 1.10 | 0.83 to 1.47 |
| eu-west-2@Other | 1 | 1.13 | 0.78 to 1.64 |
| ap-southeast-1 | 1 | 1.25 | 1.03 to 1.53 |
| eu-south-2@Other | 1 | 1.31 | 0.23 to 7.61 |
| us-east-2@Other | 1 | 1.38 | 0.95 to 2.01 |
| me-central-1@Other | 1 | 1.44 | 0.51 to 4.07 |
| ap-southeast-2@Other | 1 | 1.52 | 1.20 to 1.93 |
| ap-east-1@Other | 1 | 1.81 | 0.65 to 5.06 |
| ap-northeast-3@Other | 1 | 1.99 | 0.63 to 6.33 |
| eu-south-1@Other | 1 | 2.20 | 0.86 to 5.60 |
| il-central-1@Other | 1 | 2.56 | 0.89 to 7.37 |
| ap-southeast-3@Other | 1 | 3.00 | 1.10 to 8.18 |
| ap-south-2@Other | 1 | 4.23 | 1.78 to 10.06 |
| ap-south-1@Other | 1 | 4.76 | 2.71 to 8.36 |
| ap-southeast-4@Other | 1 | 5.36 | 2.00 to 14.35 |
| af-south-1@Other | 1 | 7.18 | 3.33 to 15.46 |

## Region multipliers, scope2_lbm

| Region | Companies | Multiplier | 90% range |
| --- | --- | --- | --- |
| ca-central-1@Other | 1 | 0.01 | 0.00 to 0.02 |
| eu-north-1@Other | 1 | 0.12 | 0.04 to 0.38 |
| sa-east-1@Other | 1 | 0.12 | 0.06 to 0.24 |
| eu-west-3@Other | 1 | 0.34 | 0.20 to 0.57 |
| eu-west-3 | 1 | 0.38 | 0.28 to 0.53 |
| us-east-1@Other | 1 | 0.45 | 0.21 to 0.95 |
| us-west-2@Other | 1 | 0.47 | 0.18 to 1.19 |
| ap-northeast-1@Other | 1 | 0.55 | 0.14 to 2.16 |
| eu-central-2@Other | 1 | 0.56 | 0.17 to 1.83 |
| us-west-2 | 1 | 0.61 | 0.48 to 0.76 |
| eu-south-2@Other | 1 | 0.61 | 0.12 to 3.06 |
| eu-west-1@Other | 1 | 0.64 | 0.40 to 1.01 |
| us-west-1@Other | 1 | 0.71 | 0.24 to 2.14 |
| eu-west-2@Other | 1 | 0.72 | 0.44 to 1.18 |
| eu-west-2 | 1 | 0.79 | 0.67 to 0.93 |
| eu-central-1@Other | 1 | 0.89 | 0.57 to 1.37 |
| us-east-1 | 1 | 0.89 | 0.79 to 1.00 |
| eu-central-1 | 1 | 0.99 | 0.87 to 1.13 |
| eu-west-1 | 1 | 1.06 | 1.00 to 1.12 |
| us-east-2 | 1 | 1.10 | 0.83 to 1.44 |
| ap-southeast-1@Other | 1 | 1.36 | 0.87 to 2.13 |
| ap-northeast-2@Other | 1 | 1.55 | 0.42 to 5.70 |
| us-east-2@Other | 1 | 1.55 | 0.91 to 2.63 |
| ap-southeast-2 | 1 | 1.81 | 1.24 to 2.66 |
| ap-southeast-1 | 1 | 1.87 | 1.51 to 2.31 |
| me-central-1@Other | 1 | 1.88 | 0.53 to 6.64 |
| ap-southeast-2@Other | 1 | 2.14 | 1.50 to 3.05 |
| eu-south-1@Other | 1 | 2.49 | 0.83 to 7.47 |
| ap-northeast-3@Other | 1 | 3.08 | 0.78 to 12.15 |
| il-central-1@Other | 1 | 3.60 | 0.97 to 13.30 |
| ap-east-1@Other | 1 | 3.85 | 1.11 to 13.38 |
| ap-south-1@Other | 1 | 5.15 | 2.46 to 10.76 |
| ap-southeast-3@Other | 1 | 5.81 | 1.72 to 19.59 |
| ap-south-2@Other | 1 | 6.06 | 1.72 to 21.29 |
| af-south-1@Other | 1 | 9.18 | 4.01 to 21.02 |
| ap-southeast-4@Other | 1 | 11.00 | 3.24 to 37.33 |
