# Pooled coefficients, AWS carbon model v3.0.1

1 contributors: poncin.

Intensities are for an average contributor in an average Region, location-based method, all scopes. Spread is the typical difference between companies.

| Service | Companies | kgCO2e per $1,000 list price | Spread between companies |
| --- | --- | --- | --- |
| AmazonBedrock/other-regions | 1 | 61127.92 | ±16% |
| AmazonBedrock/eu-west-1 | 1 | 32598.60 | ±16% |
| AmazonBedrock/eu-central-1 | 1 | 1509.09 | ±16% |
| AmazonDynamoDB | 1 | 460.47 | ±16% |
| AmazonAthena | 1 | 409.54 | ±16% |
| AWSLambda | 1 | 338.76 | ±16% |
| AmazonS3:instant-archive | 1 | 326.45 | ±16% |
| AmazonRedshift | 1 | 245.75 | ±16% |
| AmazonSageMaker | 1 | 212.79 | ±16% |
| AWSCloudTrail | 1 | 199.37 | ±16% |
| AmazonECS | 1 | 184.17 | ±16% |
| AmazonS3:infrequent | 1 | 169.09 | ±16% |
| AmazonEFS | 1 | 156.16 | ±16% |
| AmazonES | 1 | 141.75 | ±16% |
| AmazonVPC | 1 | 130.04 | ±16% |
| AmazonElastiCache | 1 | 109.67 | ±16% |
| AmazonEC2:accelerated | 1 | 103.05 | ±16% |
| AmazonS3:archive | 1 | 94.06 | ±16% |
| AmazonEC2:compute-storage-xen | 1 | 88.22 | ±16% |
| AmazonRoute53 | 1 | 84.69 | ±16% |
| AmazonFSx | 1 | 79.53 | ±16% |
| AmazonAppStream | 1 | 75.54 | ±16% |
| AmazonEC2:compute-c | 1 | 68.49 | ±16% |
| AmazonEC2:compute-r | 1 | 67.10 | ±16% |
| AmazonRDS | 1 | 66.48 | ±16% |
| AmazonS3:storage | 1 | 57.44 | ±16% |
| AWSGlue | 1 | 56.10 | ±16% |
| AmazonEC2:highmem | 1 | 55.13 | ±16% |
| AmazonEC2:compute | 1 | 48.29 | ±16% |
| AmazonEC2:compute-graviton | 1 | 47.28 | ±16% |
| AmazonEC2:compute-storage | 1 | 43.20 | ±16% |
| AmazonCloudWatch | 1 | 29.87 | ±16% |
| AmazonCloudFront | 1 | 29.66 | ±16% |
| AmazonQuickSight | 1 | 22.22 | ±16% |
| AmazonEC2:ebs@Other | 1 | 16.76 | ±16% |
| AmazonEC2:compute-pg | 1 | 15.03 | ±16% |
| AmazonEC2:ebs | 1 | 10.32 | ±16% |
| AmazonEC2:xen | 1 | 8.79 | ±16% |
| AmazonEC2:snapshot@Other | 1 | 6.50 | ±16% |

## Region multipliers, scope1_3_lbm

| Region | Companies | Multiplier | 90% range |
| --- | --- | --- | --- |
| sa-east-1@Other | 1 | 0.30 | 0.15 to 0.61 |
| ap-northeast-1@Other | 1 | 0.35 | 0.11 to 1.13 |
| eu-north-1@Other | 1 | 0.41 | 0.16 to 1.08 |
| us-east-1@Other | 1 | 0.49 | 0.32 to 0.75 |
| us-west-2 | 1 | 0.49 | 0.39 to 0.62 |
| us-west-2@Other | 1 | 0.51 | 0.34 to 0.77 |
| ca-central-1@Other | 1 | 0.54 | 0.23 to 1.29 |
| ap-southeast-2 | 1 | 0.57 | 0.26 to 1.26 |
| eu-central-2@Other | 1 | 0.68 | 0.25 to 1.87 |
| eu-west-1@Other | 1 | 0.72 | 0.55 to 0.94 |
| us-east-1 | 1 | 0.74 | 0.65 to 0.84 |
| us-east-2 | 1 | 0.85 | 0.67 to 1.08 |
| eu-central-1 | 1 | 0.90 | 0.79 to 1.01 |
| eu-west-3@Other | 1 | 0.90 | 0.68 to 1.18 |
| ap-northeast-2@Other | 1 | 0.93 | 0.31 to 2.80 |
| eu-central-1@Other | 1 | 0.94 | 0.71 to 1.25 |
| eu-west-3 | 1 | 0.99 | 0.70 to 1.39 |
| us-west-1@Other | 1 | 1.01 | 0.34 to 3.01 |
| eu-west-2 | 1 | 1.01 | 0.82 to 1.25 |
| eu-west-1 | 1 | 1.03 | 0.97 to 1.09 |
| ap-southeast-1@Other | 1 | 1.09 | 0.81 to 1.47 |
| eu-west-2@Other | 1 | 1.12 | 0.77 to 1.62 |
| ap-southeast-1 | 1 | 1.27 | 1.05 to 1.53 |
| us-east-2@Other | 1 | 1.34 | 0.90 to 1.99 |
| eu-south-2@Other | 1 | 1.35 | 0.23 to 7.93 |
| ap-southeast-2@Other | 1 | 1.50 | 1.18 to 1.91 |
| me-central-1@Other | 1 | 1.51 | 0.54 to 4.28 |
| ap-east-1@Other | 1 | 1.86 | 0.65 to 5.31 |
| ap-northeast-3@Other | 1 | 2.01 | 0.61 to 6.63 |
| eu-south-1@Other | 1 | 2.24 | 0.86 to 5.86 |
| il-central-1@Other | 1 | 2.69 | 0.93 to 7.78 |
| ap-southeast-3@Other | 1 | 3.21 | 1.19 to 8.64 |
| ap-south-2@Other | 1 | 4.42 | 1.90 to 10.24 |
| ap-south-1@Other | 1 | 4.71 | 2.66 to 8.36 |
| ap-southeast-4@Other | 1 | 5.65 | 2.13 to 14.95 |
| af-south-1@Other | 1 | 7.23 | 3.29 to 15.90 |

## Region multipliers, scope2_lbm

| Region | Companies | Multiplier | 90% range |
| --- | --- | --- | --- |
| ca-central-1@Other | 1 | 0.01 | 0.00 to 0.02 |
| sa-east-1@Other | 1 | 0.12 | 0.06 to 0.24 |
| eu-north-1@Other | 1 | 0.13 | 0.04 to 0.46 |
| eu-west-3@Other | 1 | 0.34 | 0.20 to 0.57 |
| eu-west-3 | 1 | 0.41 | 0.31 to 0.53 |
| us-east-1@Other | 1 | 0.44 | 0.21 to 0.93 |
| us-west-2@Other | 1 | 0.46 | 0.18 to 1.18 |
| ap-northeast-1@Other | 1 | 0.55 | 0.14 to 2.16 |
| eu-central-2@Other | 1 | 0.57 | 0.18 to 1.84 |
| us-west-2 | 1 | 0.61 | 0.48 to 0.77 |
| eu-south-2@Other | 1 | 0.61 | 0.12 to 3.07 |
| eu-west-1@Other | 1 | 0.63 | 0.40 to 1.01 |
| us-west-1@Other | 1 | 0.71 | 0.23 to 2.15 |
| eu-west-2@Other | 1 | 0.71 | 0.44 to 1.16 |
| eu-west-2 | 1 | 0.78 | 0.67 to 0.92 |
| eu-central-1@Other | 1 | 0.86 | 0.56 to 1.34 |
| us-east-1 | 1 | 0.89 | 0.80 to 1.00 |
| eu-central-1 | 1 | 0.99 | 0.88 to 1.13 |
| eu-west-1 | 1 | 1.06 | 1.00 to 1.12 |
| us-east-2 | 1 | 1.10 | 0.83 to 1.44 |
| ap-southeast-1@Other | 1 | 1.34 | 0.86 to 2.10 |
| us-east-2@Other | 1 | 1.53 | 0.88 to 2.65 |
| ap-northeast-2@Other | 1 | 1.55 | 0.42 to 5.71 |
| ap-southeast-2 | 1 | 1.82 | 1.26 to 2.63 |
| ap-southeast-1 | 1 | 1.87 | 1.52 to 2.30 |
| me-central-1@Other | 1 | 1.90 | 0.55 to 6.66 |
| ap-southeast-2@Other | 1 | 2.12 | 1.49 to 3.03 |
| eu-south-1@Other | 1 | 2.49 | 0.82 to 7.55 |
| ap-northeast-3@Other | 1 | 3.08 | 0.78 to 12.22 |
| il-central-1@Other | 1 | 3.63 | 0.99 to 13.31 |
| ap-east-1@Other | 1 | 3.87 | 1.11 to 13.42 |
| ap-south-1@Other | 1 | 5.11 | 2.41 to 10.83 |
| ap-southeast-3@Other | 1 | 5.90 | 1.77 to 19.62 |
| ap-south-2@Other | 1 | 6.10 | 1.77 to 21.04 |
| af-south-1@Other | 1 | 9.14 | 3.96 to 21.11 |
| ap-southeast-4@Other | 1 | 11.08 | 3.33 to 36.93 |
